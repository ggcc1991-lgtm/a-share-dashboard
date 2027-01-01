"""Tushare 优先调用；IP 策略/超时等失败后粘性标记，后续调用直接返回 None 让调用方走备份源。"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_pro = None
_sticky_fail = False
_logged = False
_last_error = ""


def reset_sticky() -> None:
    global _sticky_fail, _logged, _last_error
    _sticky_fail = False
    _logged = False
    _last_error = ""


def is_sticky_failed() -> bool:
    return _sticky_fail


def last_error() -> str:
    return _last_error


def _should_sticky(msg: str) -> bool:
    m = (msg or "").lower()
    keys = (
        "api_or_ip_policy",
        "already active from",
        "timeout",
        "timed out",
        "connection",
        "rate limit",
        "too many",
        "频率",
        "超限",
        "限频",
        "无权",
        "权限",
        "积分",
        "404",
        "not found",
        "502",
        "bad gateway",
        "503",
        "token不对",
        "token invalid",
        "http error",
    )
    return any(k in m or k in (msg or "") for k in keys)


def get_pro_safe():
    """返回 pro 或 None（已 sticky 失败时）。不抛异常。"""
    global _pro, _sticky_fail, _logged, _last_error
    import os as _os
    if _os.environ.get("TUSHARE_SKIP", "").strip().lower() in ("1", "true", "yes"):
        _sticky_fail = True
        _last_error = _last_error or "TUSHARE_SKIP"
        return None
    if Path(__file__).with_name(".smoke_force_backup").exists():
        _sticky_fail = True
        _last_error = _last_error or "smoke_force_backup"
        return None
    if _sticky_fail:
        return None
    if _pro is not None:
        return _pro
    try:
        from client import get_pro  # type: ignore

        _pro = get_pro()
        return _pro
    except Exception as e:
        _last_error = f"{type(e).__name__}: {e}"
        _sticky_fail = True
        if not _logged:
            print(f"[tushare] get_pro failed → sticky backup: {_last_error[:180]}", flush=True)
            _logged = True
        return None


def call(api_name: str, **kwargs) -> Optional[Any]:
    """调用 pro.<api_name>(**kwargs)。成功返回 DataFrame/结果，失败返回 None。"""
    global _sticky_fail, _logged, _last_error
    pro = get_pro_safe()
    if pro is None:
        return None
    fn = getattr(pro, api_name, None)
    if fn is None:
        _last_error = f"unknown api {api_name}"
        print(f"[tushare] {_last_error}", flush=True)
        return None
    try:
        df = fn(**kwargs)
        return df
    except Exception as e:
        msg = str(e)
        _last_error = f"{api_name}: {type(e).__name__}: {msg}"
        if _should_sticky(msg):
            _sticky_fail = True
        if not _logged:
            print(f"[tushare] {_last_error[:200]} → {'sticky ' if _sticky_fail else ''}backup", flush=True)
            _logged = True
        else:
            print(f"[tushare] {_last_error[:160]}", flush=True)
        return None


def df_empty(df) -> bool:
    try:
        return df is None or getattr(df, "empty", True)
    except Exception:
        return True
