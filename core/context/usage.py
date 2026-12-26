"""真实 token usage 回灌：采集流式/非流式响应的 prompt_tokens，校准估算器。

- normalize_usage：兼容 OpenAI（prompt_tokens/completion_tokens）与 Ollama（prompt_eval_count/eval_count）
- record_stream_usage：用 TokenCounter 估算本次请求 prompt tokens，与真实值比较并写入校准器
- 校准系数按模型（provider:model）持久化到 DATA_DIR/context/calibration.json（原子写），EMA 更新
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from .token_counter import TokenCalibrator

_LOCK = threading.RLock()
_CACHE: Dict[str, TokenCalibrator] = {}


def default_calibration_path() -> Path:
    try:
        from config.settings import DATA_DIR
        base = Path(DATA_DIR)
    except Exception:
        base = Path(os.environ.get("APPDATA", os.path.expanduser("~"))) / "smartDesktop"
    return base / "context" / "calibration.json"


def normalize_usage(usage: Any) -> Dict[str, Optional[int]]:
    """把不同厂商的 usage 字段统一成 {prompt_tokens, completion_tokens, total_tokens}。"""
    out: Dict[str, Optional[int]] = {"prompt_tokens": None, "completion_tokens": None, "total_tokens": None}
    if not isinstance(usage, dict):
        return out

    def _int(v):
        try:
            return int(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    pt = _int(usage.get("prompt_tokens", usage.get("input_tokens", usage.get("prompt_eval_count"))))
    ct = _int(usage.get("completion_tokens", usage.get("output_tokens", usage.get("eval_count"))))
    tt = _int(usage.get("total_tokens"))
    if tt is None and pt is not None and ct is not None:
        tt = pt + ct
    out["prompt_tokens"] = pt
    out["completion_tokens"] = ct
    out["total_tokens"] = tt
    return out


def _load_calibrator(path: Path) -> TokenCalibrator:
    key = str(path)
    with _LOCK:
        cal = _CACHE.get(key)
        if cal is not None:
            return cal
        cal = TokenCalibrator()
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                for k, v in (data.get("ratios") or {}).items():
                    try:
                        cal._ratios[str(k)] = float(v)
                    except (TypeError, ValueError):
                        pass
        except Exception:
            pass
        _CACHE[key] = cal
        return cal


def _save_calibrator(path: Path, cal: TokenCalibrator) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "ratios": {k: round(float(v), 6) for k, v in cal._ratios.items()},
        }
        tmp = path.with_name(path.name + f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def record_usage(model_key: str, estimated_prompt_tokens: int, usage: Any, *,
                 provider: str = "", model: str = "", trace_id: str = "",
                 session_id: str = "", path: Optional[str] = None,
                 log: bool = True) -> Optional[Dict[str, Any]]:
    """记录一次真实 usage 并更新校准系数；无 actual prompt tokens 时返回 None。"""
    norm = normalize_usage(usage)
    actual = norm["prompt_tokens"]
    if not model_key or not estimated_prompt_tokens or not actual:
        return None
    if actual <= 0 or estimated_prompt_tokens <= 0:
        return None
    p = Path(path) if path else default_calibration_path()
    with _LOCK:
        cal = _load_calibrator(p)
        factor = cal.observe(model_key, int(estimated_prompt_tokens), int(actual))
        _save_calibrator(p, cal)
    rec = {
        "event": "context_usage_calibration",
        "model_key": model_key,
        "provider": provider,
        "model": model,
        "estimated_prompt_tokens": int(estimated_prompt_tokens),
        "actual_prompt_tokens": int(actual),
        "completion_tokens": norm["completion_tokens"],
        "total_tokens": norm["total_tokens"],
        "factor": round(float(factor), 4) if factor else None,
        "deviation_pct": round((float(factor) - 1.0) * 100, 1) if factor else None,
        "trace_id": trace_id,
        "session_id": session_id,
    }
    if log:
        try:
            from logger import get_logger
            get_logger().info(
                "context_usage_calibration " + json.dumps(rec, ensure_ascii=False, default=str),
                trace_id=trace_id, session_id=session_id,
            )
        except Exception:
            pass
    return rec


def get_factor(model_key: str, path: Optional[str] = None) -> float:
    p = Path(path) if path else default_calibration_path()
    with _LOCK:
        cal = _load_calibrator(p)
        return cal.factor(model_key)


def record_stream_usage(usage: Any, messages: Any, tools_param: Any, *,
                        provider: str = "", model: str = "", trace_id: str = "",
                        session_id: str = "", path: Optional[str] = None,
                        log: bool = True) -> Optional[Dict[str, Any]]:
    """从流式结果事件里的 usage 回灌：自动估算消息+tools schema 的 prompt tokens 并记录。"""
    norm = normalize_usage(usage)
    if not norm.get("prompt_tokens"):
        return None
    try:
        from .policy import load_policy
        from .token_counter import make_counter
        counter = make_counter(load_policy())
        total, _sys, _hist = counter.count_messages_split(messages or [])
        estimated = total + counter.count_tools(tools_param)
    except Exception:
        return None
    model_key = f"{provider}:{model}" if provider or model else "unknown"
    return record_usage(
        model_key, estimated, norm, provider=provider, model=model,
        trace_id=trace_id, session_id=session_id, path=path, log=log,
    )
