"""Repo-relative paths for GitHub Actions and local runs.

GITHUB_WORKSPACE wins when set; otherwise the repository root is the parent of
this pipelines/ directory. Never use machine-specific absolute paths.
"""
from __future__ import annotations

import os
from pathlib import Path


def dashboard_root() -> Path:
    env = (os.environ.get("GITHUB_WORKSPACE") or os.environ.get("DASHBOARD_ROOT") or "").strip()
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parents[1]


ROOT = dashboard_root()
PIPELINES = ROOT / "pipelines"
DATA = ROOT / "data"
SCRIPTS = ROOT / "scripts"
BOTTOM_WORK = PIPELINES / "bottom"
EMOTION_ROOT = PIPELINES / "emotion"
ETF_ROOT = PIPELINES / "etf_momentum"
OPENROUTER_ROOT = PIPELINES / "openrouter"
GPU_ROOT = PIPELINES / "gpu"
TUSHARE_ROOT = PIPELINES / "tushare"
OPENROUTER_JSON = ROOT / "openrouter" / "data" / "openrouter.json"
SENTIMENT_HISTORY = ROOT / "sentiment" / "data" / "history.json"
MOMENTUM_JSON = ROOT / "momentum" / "data" / "momentum.json"
