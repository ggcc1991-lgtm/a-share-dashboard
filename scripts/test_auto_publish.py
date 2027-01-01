#!/usr/bin/env python3
"""Safety tests for auto_publish.py. Uses a local git remote; never touches GitHub."""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "auto_publish.py"


def load_publisher():
    spec = importlib.util.spec_from_file_location("auto_publish", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def git(args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def make_remote(root: Path, files: dict[str, object]) -> Path:
    src = root / "src"
    bare = root / "remote.git"
    src.mkdir()
    git(["init", "-b", "main"], src)
    for rel, obj in files.items():
        path = src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    git(["add", "."], src)
    git(["-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-m", "seed"], src)
    git(["clone", "--bare", str(src), str(bare)], root)
    return bare


def run_pub(args):
    proc = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        payload = {"stdout": proc.stdout, "stderr": proc.stderr}
    return proc.returncode, payload


def main() -> int:
    results = []
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        remote_hist = {
            "generated_at": "2026-12-31T15:33:10+08:00",
            "points": [{"d": "2026-12-29", "v": 7}, {"d": "2026-12-30", "v": 7}, {"d": "2026-12-31", "v": 8}],
        }
        remote = make_remote(root, {"data/score_history.json": remote_hist, "data/bottom.json": {"as_of": "2026-12-31", "generated_at": "x", "indicators": [1]*12, "triggered_count": 8, "total": 12}})
        cfg = {
            "repo": "local/test",
            "branch": "main",
            "remote_url": str(remote),
            "pages_base": "https://example.invalid/",
            "lock_path": str(root / "lock"),
            "columns": {
                "bottom": {
                    "publish_allowed": True,
                    "files": [
                        {
                            "repo_path": "data/score_history.json",
                            "local_path": str(root / "candidate.json"),
                            "required_keys": ["points"],
                            "history": "append",
                            "ignore_keys": ["live"],
                        }
                    ],
                }
            },
        }
        cfg_path = root / "cfg.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

        # (a) out-of-whitelist
        code, payload = run_pub(["--column", "bottom", "--config", str(cfg_path), "--dry-run", "--file", "index.html=/tmp/nope.html"])
        ok = code != 0 and "out-of-whitelist" in json.dumps(payload)
        results.append({"test": "a_out_of_whitelist", "ok": ok, "code": code, "payload": payload})

        # (b) fake secret
        secret = dict(remote_hist)
        secret["note"] = "ghp_" + ("A" * 24)
        (root / "candidate.json").write_text(json.dumps(secret), encoding="utf-8")
        code, payload = run_pub(["--column", "bottom", "--config", str(cfg_path), "--dry-run"])
        ok = code != 0 and "secret scan rejected" in json.dumps(payload)
        results.append({"test": "b_fake_secret", "ok": ok, "code": code, "payload": payload})

        # (c) truncated history
        truncated = {"generated_at": "x", "points": [{"d": "2026-12-31", "v": 8}]}
        (root / "candidate.json").write_text(json.dumps(truncated), encoding="utf-8")
        code, payload = run_pub(["--column", "bottom", "--config", str(cfg_path), "--dry-run"])
        ok = code != 0 and ("shrank" in json.dumps(payload) or "lost historical" in json.dumps(payload))
        results.append({"test": "c_truncated_history", "ok": ok, "code": code, "payload": payload})

        # empty json
        (root / "candidate.json").write_text("", encoding="utf-8")
        code, payload = run_pub(["--column", "bottom", "--config", str(cfg_path), "--dry-run"])
        ok = code != 0 and "empty" in json.dumps(payload)
        results.append({"test": "c_empty_json", "ok": ok, "code": code, "payload": payload})

        # (d) unchanged
        (root / "candidate.json").write_text(json.dumps(remote_hist, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        code, payload = run_pub(["--column", "bottom", "--config", str(cfg_path), "--dry-run"])
        ok = code == 0 and payload.get("status") == "no change"
        results.append({"test": "d_unchanged_noop", "ok": ok, "code": code, "payload": payload})

        # rewritten historical value
        rewritten = json.loads(json.dumps(remote_hist))
        rewritten["points"][0]["v"] = 1
        rewritten["points"].append({"d": "2027-01-01", "v": 8})
        (root / "candidate.json").write_text(json.dumps(rewritten), encoding="utf-8")
        code, payload = run_pub(["--column", "bottom", "--config", str(cfg_path), "--dry-run"])
        ok = code != 0 and "rewrote historical" in json.dumps(payload)
        results.append({"test": "c_rewritten_history", "ok": ok, "code": code, "payload": payload})

        pub = load_publisher()
        token = "ghs_" + ("B" * 36)
        old_github = os.environ.get("GITHUB_TOKEN")
        old_gh = os.environ.get("GH_TOKEN")
        try:
            os.environ["GITHUB_TOKEN"] = token
            os.environ.pop("GH_TOKEN", None)
            header = pub.git_http_extraheader()
            env = pub.git_process_env({})
            decoded = ""
            if header and header.startswith("AUTHORIZATION: basic "):
                decoded = base64.b64decode(header.split(" ", 2)[2]).decode("utf-8")
            leaked = token in json.dumps({"header": header, "env_keys": list(env)})
            ok = (
                header is not None
                and header.startswith("AUTHORIZATION: basic ")
                and "bearer" not in header.lower()
                and decoded == f"x-access-token:{token}"
                and env.get("GIT_CONFIG_KEY_0") == "http.https://github.com/.extraheader"
                and env.get("GIT_CONFIG_VALUE_0") == header
                and token not in (env.get("GIT_CONFIG_VALUE_0") or "")
                and pub.git_auth_args() == []
                and token not in pub.redact(f"fatal: {token} {header}")
                and not leaked
            )
            results.append({
                "test": "e_github_https_basic_auth_header",
                "ok": ok,
                "header_scheme": None if not header else header.split(" ", 2)[:2],
                "decoded_user": decoded.split(":", 1)[0] if decoded else "",
            })

            os.environ.pop("GITHUB_TOKEN", None)
            os.environ.pop("GH_TOKEN", None)
            ok = pub.git_http_extraheader() is None and "GIT_CONFIG_VALUE_0" not in pub.git_process_env({})
            results.append({"test": "e_no_token_uses_existing_git_credentials", "ok": ok})
        finally:
            if old_github is None:
                os.environ.pop("GITHUB_TOKEN", None)
            else:
                os.environ["GITHUB_TOKEN"] = old_github
            if old_gh is None:
                os.environ.pop("GH_TOKEN", None)
            else:
                os.environ["GH_TOKEN"] = old_gh

    print(json.dumps({"ok": all(r["ok"] for r in results), "results": results}, ensure_ascii=False, indent=2))
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
