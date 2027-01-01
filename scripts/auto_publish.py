#!/usr/bin/env python3
"""Unified dashboard data publisher.

Default is dry-run: fetch origin/main, run every guard, and never commit or push.
A real publish requires --publish, and columns marked publish_allowed=false stay refused.
Never force-pushes. Only whitelisted repo paths may be written.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
DEFAULT_CONFIG = HERE / "publish_columns.json"

SECRET_PATTERNS = [
    ("github_pat", re.compile(r"ghp_[A-Za-z0-9]{20,}")),
    ("github_fine_grained", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("github_oauth", re.compile(r"gho_[A-Za-z0-9]{20,}")),
    ("openai_style_key", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("private_key", re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY-----")),
    ("jwt", re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("bearer_token", re.compile(r"Bearer\s+[A-Za-z0-9._\-]{16,}")),
    ("slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("assigned_secret", re.compile(r"(?i)(api[_-]?key|secret|password|cookie)\s*[:=]\s*['\"][^'\"]{8,}['\"]")),
    ("gh_token_assignment", re.compile(r"GH_TOKEN\s*[:=]\s*\S+")),
]


class PublishError(Exception):
    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def parse_json_bytes(data: bytes, label: str):
    if not data or not data.strip():
        raise PublishError(f"{label}: empty file")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PublishError(f"{label}: not utf-8 ({exc})") from exc

    def bad(value):
        raise ValueError(f"invalid constant {value}")

    try:
        obj = json.loads(text, parse_constant=bad)
    except Exception as exc:
        raise PublishError(f"{label}: invalid JSON ({exc})") from exc
    if obj is None or obj == {} or obj == []:
        raise PublishError(f"{label}: empty JSON")
    return obj


def scan_secrets(data: bytes, label: str) -> list[str]:
    text = data.decode("utf-8", errors="replace")
    hits = []
    for name, pat in SECRET_PATTERNS:
        if pat.search(text):
            hits.append(name)
    if hits:
        raise PublishError(f"{label}: secret scan rejected ({', '.join(hits)})")
    return hits


def require_keys(obj, keys: list[str], label: str) -> None:
    if not isinstance(obj, dict):
        raise PublishError(f"{label}: top-level JSON must be an object")
    missing = [k for k in keys if k not in obj]
    if missing:
        raise PublishError(f"{label}: missing required keys {missing}")


def check_min_lists(obj, mins: dict, label: str) -> None:
    for key, minimum in (mins or {}).items():
        value = obj.get(key) if isinstance(obj, dict) else None
        if not isinstance(value, list) or len(value) < int(minimum):
            got = len(value) if isinstance(value, list) else type(value).__name__
            raise PublishError(f"{label}: {key} length {got} < required {minimum}")


def _date_of(item) -> str | None:
    if isinstance(item, dict):
        for key in ("d", "date", "tradeDate"):
            if key in item and item[key] not in (None, ""):
                return str(item[key])[:10]
    elif isinstance(item, str) and re.match(r"\d{4}-\d{2}-\d{2}", item):
        return item[:10]
    return None


def collect_series(obj, prefix: str = "") -> dict[str, list]:
    found: dict[str, list] = {}
    if isinstance(obj, dict):
        dates = obj.get("dates")
        series = obj.get("series")
        if isinstance(dates, list) and dates and all(isinstance(x, str) for x in dates) and isinstance(series, dict):
            found[prefix + "dates"] = dates
            for name, values in series.items():
                if isinstance(values, list) and len(values) == len(dates):
                    found[prefix + "series." + str(name)] = [
                        {"d": dates[i], "v": values[i]} for i in range(len(dates))
                    ]
        for key, value in obj.items():
            if key in ("dates", "series") and prefix + "dates" in found:
                continue
            child = prefix + str(key)
            if isinstance(value, list) and value and all(isinstance(x, dict) and _date_of(x) for x in value):
                found[child] = value
            elif isinstance(value, list) and value and all(isinstance(x, str) and re.match(r"\d{4}-\d{2}-\d{2}", x) for x in value):
                found[child] = value
            elif isinstance(value, (dict, list)):
                found.update(collect_series(value, child + "."))
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            if isinstance(value, (dict, list)):
                found.update(collect_series(value, f"{prefix}{i}."))
    return found


def _strip(item, ignore: set[str]):
    if isinstance(item, dict):
        return {k: _strip(v, ignore) for k, v in item.items() if k not in ignore}
    if isinstance(item, list):
        return [_strip(v, ignore) for v in item]
    return item



def _null_fill_only(before, after) -> bool:
    """Allow a previously missing historical value to be filled; reject any other rewrite."""
    if before is None and after is not None:
        return True
    if isinstance(before, dict) and isinstance(after, dict):
        if set(before) - set(after):
            return False
        for key, value in before.items():
            if not _null_fill_only(value, after.get(key)) and value != after.get(key):
                return False
        return True
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        return all(_null_fill_only(a, b) or a == b for a, b in zip(before, after))
    return False


def check_append_history(remote, candidate, label: str, ignore_keys: list[str] | None = None) -> list[str]:
    ignore = set(ignore_keys or [])
    old = collect_series(remote)
    new = collect_series(candidate)
    notes = []
    for name, old_arr in old.items():
        if name not in new:
            raise PublishError(f"{label}: history series disappeared: {name}")
        new_arr = new[name]
        if len(new_arr) < len(old_arr):
            raise PublishError(f"{label}: {name} shrank {len(old_arr)} -> {len(new_arr)}")
        old_dates = [_date_of(x) for x in old_arr]
        new_dates = [_date_of(x) for x in new_arr]
        if any(d is None for d in old_dates + new_dates):
            continue
        new_map = {}
        for item, day in zip(new_arr, new_dates):
            new_map[day] = item
        old_last = max(old_dates) if old_dates else ""
        new_last = max(new_dates) if new_dates else ""
        if new_last < old_last:
            raise PublishError(f"{label}: {name} last date regressed {old_last} -> {new_last}")
        for item, day in zip(old_arr, old_dates):
            if day not in new_map:
                raise PublishError(f"{label}: {name} lost historical date {day}")
            if day < new_last:
                before = _strip(item, ignore)
                after = _strip(new_map[day], ignore)
                if before != after and not _null_fill_only(before, after):
                    raise PublishError(f"{label}: {name} rewrote historical date {day}")
        notes.append(f"{name}: {len(old_arr)} -> {len(new_arr)} last {old_last} -> {new_last}")
    return notes


def check_rolling_count(remote, candidate, label: str, key: str = "items") -> None:
    old = remote.get(key) if isinstance(remote, dict) else None
    new = candidate.get(key) if isinstance(candidate, dict) else None
    if not isinstance(old, list) or not isinstance(new, list):
        raise PublishError(f"{label}: rolling list {key} missing")
    if len(new) < len(old):
        raise PublishError(f"{label}: {key} count regressed {len(old)} -> {len(new)}")


def check_date_keys(remote, candidate, keys: list[str], label: str) -> None:
    if not isinstance(remote, dict) or not isinstance(candidate, dict):
        return
    for key in keys or []:
        old = str(remote.get(key) or "")[:10]
        new = str(candidate.get(key) or "")[:10]
        if re.match(r"\d{4}-\d{2}-\d{2}", old) and re.match(r"\d{4}-\d{2}-\d{2}", new) and new < old:
            raise PublishError(f"{label}: {key} regressed {old} -> {new}")


def run(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=git_process_env())
    if check and proc.returncode != 0:
        shown = " ".join(redact(part) for part in cmd)
        raise PublishError(
            f"command failed ({proc.returncode}): {shown}\n{redact((proc.stderr or proc.stdout)[-800:])}"
        )
    return proc


def fetch_remote_file(repo_dir: Path, repo_path: str) -> bytes | None:
    """Baseline is HEAD of the publish clone (origin/main at clone time)."""
    for rev in ("HEAD", "origin/main"):
        proc = subprocess.run(
            ["git", "show", f"{rev}:{repo_path}"],
            cwd=repo_dir,
            capture_output=True,
        )
        if proc.returncode == 0:
            return proc.stdout
    return None


def resolve_local_path(raw: str | Path) -> Path:
    path = Path(raw)
    if path.is_absolute():
        return path
    return (REPO_ROOT / path).resolve()


def github_token() -> str:
    return (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()


def git_http_extraheader(token: str | None = None) -> str | None:
    """GitHub HTTPS git auth uses HTTP Basic (x-access-token), not Bearer.

    The token is never placed in the remote URL. Callers should pass the
    returned header through process environment, not argv.
    """
    value = (token if token is not None else github_token()).strip()
    if not value:
        return None
    encoded = base64.b64encode(f"x-access-token:{value}".encode("utf-8")).decode("ascii")
    return f"AUTHORIZATION: basic {encoded}"


def git_auth_args() -> list[str]:
    """Kept for callers/tests; auth is applied via git_process_env() instead of argv."""
    return []


def git_process_env(base: dict | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    env["GIT_TERMINAL_PROMPT"] = "0"
    header = git_http_extraheader()
    if not header:
        return env
    count = int(env.get("GIT_CONFIG_COUNT") or "0")
    env["GIT_CONFIG_COUNT"] = str(count + 1)
    env[f"GIT_CONFIG_KEY_{count}"] = "http.https://github.com/.extraheader"
    env[f"GIT_CONFIG_VALUE_{count}"] = header
    return env


def redact(text: str) -> str:
    token = github_token()
    if token:
        text = text.replace(token, "***")
        encoded = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        text = text.replace(encoded, "***")
        header = git_http_extraheader(token)
        if header:
            text = text.replace(header, "AUTHORIZATION: basic ***")
    return text


def clone_main(url: str, dest: Path) -> str:
    run(["git", "clone", "--branch", "main", "--single-branch", url, str(dest)])
    head = run(["git", "rev-parse", "HEAD"], cwd=dest).stdout.strip()
    return head


def resolve_sources(column: dict, overrides: list[str]) -> dict[str, Path]:
    allowed = {item["repo_path"]: resolve_local_path(item["local_path"]) for item in column["files"]}
    sources = dict(allowed)
    for spec in overrides or []:
        if "=" not in spec:
            raise PublishError(f"bad --file {spec!r}, expected REPO_PATH=LOCAL_PATH")
        repo_path, local_path = spec.split("=", 1)
        repo_path = repo_path.strip().lstrip("/")
        if repo_path not in allowed:
            raise PublishError(f"out-of-whitelist file rejected: {repo_path}")
        sources[repo_path] = resolve_local_path(local_path)
    return sources


def evaluate_file(spec: dict, local: Path, remote_bytes: bytes | None) -> dict:
    label = spec["repo_path"]
    if not local.is_file():
        raise PublishError(f"{label}: source missing: {local}")
    data = local.read_bytes()
    scan_secrets(data, label)
    obj = parse_json_bytes(data, label)
    require_keys(obj, spec.get("required_keys") or [], label)
    check_min_lists(obj, spec.get("min_list") or {}, label)
    result = {
        "repo_path": label,
        "local_path": str(local),
        "bytes": len(data),
        "sha256": sha256_bytes(data),
        "changed": True,
        "history_notes": [],
    }
    if remote_bytes is None:
        result["remote"] = "absent"
        return result
    result["remote_sha256"] = sha256_bytes(remote_bytes)
    result["remote_bytes"] = len(remote_bytes)
    if data == remote_bytes:
        result["changed"] = False
        return result
    remote_obj = parse_json_bytes(remote_bytes, label + " (remote)")
    mode = spec.get("history") or "snapshot"
    if mode == "append":
        result["history_notes"] = check_append_history(
            remote_obj, obj, label, spec.get("ignore_keys")
        )
    elif mode == "rolling":
        check_rolling_count(remote_obj, obj, label, spec.get("rolling_key") or "items")
    check_date_keys(remote_obj, obj, spec.get("date_keys") or [], label)
    if isinstance(remote_obj, dict) and isinstance(obj, dict):
        for key in ("companies", "ranking", "etfs", "days"):
            if isinstance(remote_obj.get(key), list) and isinstance(obj.get(key), list):
                if len(obj[key]) < len(remote_obj[key]):
                    raise PublishError(
                        f"{label}: {key} count regressed {len(remote_obj[key])} -> {len(obj[key])}"
                    )
    return result


def pages_url(base: str, path: str) -> str:
    return base.rstrip("/") + "/" + path.lstrip("/")


def fetch_url(url: str) -> bytes:
    req = urllib.request.Request(
        url + ("&" if "?" in url else "?") + "cb=" + str(int(time.time() * 1000)),
        headers={"Cache-Control": "no-cache", "User-Agent": "dashboard-auto-publish"},
    )
    with urllib.request.urlopen(req, timeout=40) as resp:
        if resp.status != 200:
            raise PublishError(f"live fetch {url} HTTP {resp.status}")
        return resp.read()


def wait_pages(repo: str, sha: str, timeout_s: int = 240) -> dict:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        proc = subprocess.run(
            ["gh", "run", "list", "-R", repo, "--commit", sha, "--limit", "5", "--json", "databaseId,status,conclusion,workflowName,headSha"],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            runs = json.loads(proc.stdout or "[]")
            last = runs
            done = [r for r in runs if r.get("status") == "completed"]
            if done:
                ok = all(r.get("conclusion") == "success" for r in done)
                return {"ok": ok, "runs": done}
        time.sleep(8)
    return {"ok": False, "runs": last, "timeout": True}


def verify_live(base: str, expected: dict[str, bytes]) -> list[dict]:
    out = []
    for repo_path, data in expected.items():
        live = fetch_url(pages_url(base, repo_path))
        match = live == data
        out.append({
            "repo_path": repo_path,
            "match": match,
            "live_sha256": sha256_bytes(live),
            "expected_sha256": sha256_bytes(data),
            "live_bytes": len(live),
        })
        if not match:
            raise PublishError(f"live content mismatch: {repo_path}")
    return out


def publish(args) -> dict:
    cfg = load_config(Path(args.config))
    columns = cfg["columns"]
    if args.column not in columns:
        raise PublishError(f"unknown column {args.column}")
    column = columns[args.column]
    sources = resolve_sources(column, args.file)
    specs = {item["repo_path"]: item for item in column["files"]}

    lock_path = Path(args.lock or cfg.get("lock_path") or "/tmp/a-share-dashboard-publish.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = open(lock_path, "a+")
    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
    tmp = Path(tempfile.mkdtemp(prefix="auto-publish-"))
    try:
        repo_dir = tmp / "repo"
        head = clone_main(args.remote_url or cfg["remote_url"], repo_dir)
        reports = []
        changed = []
        payloads = {}
        for repo_path, local in sources.items():
            remote_bytes = fetch_remote_file(repo_dir, repo_path)
            report = evaluate_file(specs[repo_path], local, remote_bytes)
            reports.append(report)
            payloads[repo_path] = local.read_bytes()
            if report["changed"]:
                changed.append(repo_path)

        held = not column.get("publish_allowed", True)
        result = {
            "column": args.column,
            "dry_run": not args.publish or args.dry_run,
            "remote_head": head,
            "files": reports,
            "changed": changed,
            "held": held,
            "hold_reason": column.get("hold_reason"),
            "status": None,
        }
        if not changed:
            result["status"] = "no change"
            return result
        if result["dry_run"]:
            result["status"] = "dry-run: guards passed, would update " + ", ".join(changed)
            if held:
                result["status"] += "; publish is held"
            if args.verify_ui:
                result["ui"] = run_ui(cfg, column)
            return result
        if held:
            raise PublishError(f"column {args.column} is held and will not be published: {column.get('hold_reason')}")

        for repo_path in changed:
            dest = repo_dir / repo_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(payloads[repo_path])
        run(["git", "add", "--"] + changed, cwd=repo_dir)
        staged = run(["git", "diff", "--cached", "--name-only"], cwd=repo_dir).stdout.split()
        extra = [p for p in staged if p not in specs]
        if extra:
            raise PublishError(f"staged files outside whitelist: {extra}")
        if not staged:
            result["status"] = "no change"
            return result
        message = args.message or f"{args.column}: auto publish"
        run(["git", "-c", "user.name=dashboard-auto-publish", "-c", "user.email=dashboard-auto-publish@users.noreply.github.com", "commit", "-m", message], cwd=repo_dir)
        run(["git", "fetch", "origin", "main"], cwd=repo_dir)
        ff = run(["git", "merge-base", "--is-ancestor", "origin/main", "HEAD"], cwd=repo_dir, check=False)
        if ff.returncode != 0:
            raise PublishError("refusing to push: local commit is not a fast-forward of origin/main")
        run(["git", "push", "origin", "HEAD:main"], cwd=repo_dir)
        new_sha = run(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
        result["commit"] = new_sha
        result["status"] = "published"
        if args.wait_pages:
            result["pages"] = wait_pages(cfg["repo"], new_sha)
            result["live"] = verify_live(cfg["pages_base"], {p: payloads[p] for p in changed})
            if args.verify_ui:
                result["ui"] = run_ui(cfg, column)
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        lock_fh.close()


def run_ui(cfg: dict, column: dict) -> dict:
    script = HERE / "verify_live_ui.py"
    pages = column.get("ui_pages") or []
    proc = subprocess.run(
        [sys.executable, str(script), "--base", cfg["pages_base"], *pages],
        capture_output=True,
        text=True,
    )
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        payload = {"stdout": proc.stdout[-1000:], "stderr": proc.stderr[-1000:]}
    payload["exit_code"] = proc.returncode
    if proc.returncode != 0:
        raise PublishError(f"UI smoke check failed: {payload}")
    return payload


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Guarded dashboard publisher. Default: dry-run.")
    p.add_argument("--column", required=True)
    p.add_argument("--config", default=str(DEFAULT_CONFIG))
    p.add_argument("--file", action="append", default=[], help="REPO_PATH=LOCAL_PATH override; must be whitelisted")
    p.add_argument("--dry-run", action="store_true", help="Run guards without commit or push (default)")
    p.add_argument("--publish", action="store_true", help="Commit and fast-forward push. Not used in phase 1.")
    p.add_argument("--wait-pages", action="store_true")
    p.add_argument("--verify-ui", action="store_true")
    p.add_argument("--message")
    p.add_argument("--remote-url")
    p.add_argument("--lock")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.publish and args.dry_run:
        args.publish = False
    try:
        result = publish(args)
    except PublishError as exc:
        print(json.dumps({"status": "rejected", "error": str(exc)}, ensure_ascii=False, indent=2))
        return exc.code
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
