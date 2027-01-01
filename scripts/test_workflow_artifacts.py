#!/usr/bin/env python3
"""Assert upload path -> download path -> SHA-256 check -> auto_publish target."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = {
    "refresh-bottom.yml": {
        "column": "bottom",
        "files": [
            "data/bottom.json",
            "data/history.json",
            "data/extra_history.json",
            "data/score_history.json",
        ],
        "download_path": "data",
    },
    "refresh-emotion.yml": {
        "column": "emotion",
        "files": ["sentiment/data/history.json"],
        "download_path": "sentiment/data",
    },
    "refresh-etf-momentum.yml": {
        "column": "etf_momentum",
        "files": ["momentum/data/momentum.json"],
        "download_path": "momentum/data",
    },
    "refresh-openrouter.yml": {
        "column": "openrouter",
        "files": ["openrouter/data/openrouter.json"],
        "download_path": "openrouter/data",
    },
    "refresh-gpu.yml": {
        "column": "gpu",
        "files": ["openrouter/data/openrouter.json"],
        "download_path": "openrouter/data",
    },
}


def steps(job: dict) -> list[dict]:
    return list(job.get("steps") or [])


def find_step(job: dict, uses_prefix: str | None = None, name: str | None = None) -> dict | None:
    for step in steps(job):
        if name and step.get("name") == name:
            return step
        if uses_prefix and str(step.get("uses") or "").startswith(uses_prefix):
            return step
    return None


def upload_paths(step: dict) -> list[str]:
    raw = ((step.get("with") or {}).get("path") or "")
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [line.strip() for line in str(raw).splitlines() if line.strip()]


def main() -> int:
    cfg = json.loads((ROOT / "scripts" / "publish_columns.json").read_text(encoding="utf-8"))
    problems = []
    for filename, expect in WORKFLOWS.items():
        path = ROOT / ".github" / "workflows" / filename
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        refresh = doc["jobs"]["refresh"]
        publish = doc["jobs"]["publish"]
        upload = find_step(refresh, uses_prefix="actions/upload-artifact@v4")
        download = find_step(publish, uses_prefix="actions/download-artifact@v4")
        hashes = find_step(refresh, name="Record fetched file hashes")
        assertion = find_step(publish, name="Assert downloaded artifact SHA-256")
        publish_step = find_step(publish, name="Publish through safety guards")
        if not all([upload, download, hashes, assertion, publish_step]):
            problems.append(f"{filename}: missing upload/download/hash/assert/publish step")
            continue
        uploaded = upload_paths(upload)
        if uploaded != expect["files"]:
            problems.append(f"{filename}: upload paths {uploaded} != {expect['files']}")
        recorded = str(hashes.get("run") or "")
        for rel in expect["files"]:
            if rel not in recorded:
                problems.append(f"{filename}: hash step does not record {rel}")
        dest = str((download.get("with") or {}).get("path") or "")
        if dest != expect["download_path"]:
            problems.append(f"{filename}: download path {dest!r} != {expect['download_path']!r}")
        for rel in expect["files"]:
            landed = f"{dest.rstrip('/')}/{Path(rel).name}"
            if landed != rel:
                problems.append(f"{filename}: download would write {landed} instead of {rel}")
        if "assert_artifact_sha256.py" not in str(assertion.get("run") or ""):
            problems.append(f"{filename}: publish job does not assert SHA-256")
        if "needs.refresh.outputs.artifact_sha256" not in json.dumps(assertion):
            problems.append(f"{filename}: SHA-256 assertion is not wired to fetch output")
        if f"--column {expect['column']}" not in str(publish_step.get("run") or ""):
            problems.append(f"{filename}: auto_publish column mismatch")
        publish_files = [item["repo_path"] for item in cfg["columns"][expect["column"]]["files"]]
        if publish_files != expect["files"]:
            problems.append(f"{filename}: auto_publish targets {publish_files} != {expect['files']}")
        outputs = refresh.get("outputs") or {}
        if "artifact_sha256" not in outputs:
            problems.append(f"{filename}: refresh job missing artifact_sha256 output")
        print("ok", filename, "->", expect["download_path"], expect["files"])
    if problems:
        print(json.dumps({"ok": False, "problems": problems}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({"ok": True, "workflows": sorted(WORKFLOWS)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
