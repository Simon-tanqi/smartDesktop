"""上下文预算策略配置加载（config/context_policy.yaml）。

按文件 mtime 缓存；YAML 缺失或损坏时退回内置保守默认值，不阻断主流程。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import yaml

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_POLICY_PATH = ROOT / "config" / "context_policy.yaml"


@dataclass
class ModelWindowSpec:
    window: Optional[int] = None
    max_output: int = 4096


@dataclass
class TierSpec:
    system_budget: int = 5000
    output_reserve: int = 4096
    history_groups: int = 3
    per_result_tokens: int = 1200
    max_turns: int = 15
    skill_budget: int = 0
    enable_summary: bool = False
    use_planner: bool = False


@dataclass
class ContextPolicy:
    default_window: int = 32768
    ollama_default_window: int = 4096
    safety_ratio: float = 0.05
    hard_limit_ratio: float = 0.95
    watermarks: Dict[str, float] = field(
        default_factory=lambda: {"soft": 0.60, "hard": 0.80, "emergency": 0.92}
    )
    estimator: Dict[str, float] = field(
        default_factory=lambda: {
            "cjk_per_char": 0.9,
            "ascii_per_char": 0.28,
            "per_message_overhead": 4,
            "image_tokens": 256,
        }
    )
    model_windows: Dict[str, ModelWindowSpec] = field(default_factory=dict)
    tiers: Dict[str, TierSpec] = field(default_factory=dict)


def _parse_policy(raw: Dict[str, Any]) -> ContextPolicy:
    c = (raw or {}).get("context", raw) or {}
    policy = ContextPolicy()
    policy.default_window = int(c.get("default_window", policy.default_window))
    policy.ollama_default_window = int(c.get("ollama_default_window", policy.ollama_default_window))
    policy.safety_ratio = float(c.get("safety_ratio", policy.safety_ratio))
    policy.hard_limit_ratio = float(c.get("hard_limit_ratio", policy.hard_limit_ratio))

    for k, v in (c.get("watermarks") or {}).items():
        try:
            policy.watermarks[str(k)] = float(v)
        except (TypeError, ValueError):
            pass
    for k, v in (c.get("estimator") or {}).items():
        try:
            policy.estimator[str(k)] = float(v)
        except (TypeError, ValueError):
            pass

    for key, spec in (c.get("model_windows") or {}).items():
        if not isinstance(spec, dict):
            continue
        win = spec.get("window")
        policy.model_windows[str(key)] = ModelWindowSpec(
            window=None if win in (None, "", "null") else int(win),
            max_output=int(spec.get("max_output", 4096)),
        )

    for name, spec in (c.get("tiers") or {}).items():
        if not isinstance(spec, dict):
            continue
        policy.tiers[str(name)] = TierSpec(
            system_budget=int(spec.get("system_budget", 5000)),
            output_reserve=int(spec.get("output_reserve", 4096)),
            history_groups=int(spec.get("history_groups", 3)),
            per_result_tokens=int(spec.get("per_result_tokens", 1200)),
            max_turns=int(spec.get("max_turns", 15)),
            skill_budget=int(spec.get("skill_budget", 0)),
            enable_summary=bool(spec.get("enable_summary", False)),
            use_planner=bool(spec.get("use_planner", False)),
        )
    return policy


_CACHE: Dict[str, Tuple[float, ContextPolicy]] = {}


def load_policy(path: Optional[str] = None) -> ContextPolicy:
    """加载策略；按 (path, mtime) 缓存。出错时返回默认策略。"""
    p = Path(path) if path else DEFAULT_POLICY_PATH
    try:
        mtime = os.path.getmtime(p)
    except OSError:
        return ContextPolicy()
    key = str(p)
    cached = _CACHE.get(key)
    if cached and abs(cached[0] - mtime) < 1e-6:
        return cached[1]
    try:
        with open(p, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        policy = _parse_policy(raw)
    except Exception:
        policy = ContextPolicy()
    _CACHE[key] = (mtime, policy)
    return policy


def resolve_window(policy: ContextPolicy, provider: str, model: str,
                   model_config: Optional[Dict[str, Any]] = None) -> Tuple[int, str]:
    """解析模型上下文窗口，返回 (window, source)。

    优先级：模型配置显式 context_window/window → provider:model → model → provider → 默认。
    窗口为 null（如 Ollama 未声明 num_ctx）时用 Ollama 保守兜底。
    """
    if isinstance(model_config, dict):
        explicit = model_config.get("context_window") or model_config.get("window")
        if explicit:
            try:
                return int(explicit), "model_config"
            except (TypeError, ValueError):
                pass
    keys = []
    if provider and model:
        keys.append(f"{provider}:{model}")
    if model:
        keys.append(str(model))
    if provider:
        keys.append(str(provider))
    for k in keys:
        if k in policy.model_windows:
            w = policy.model_windows[k].window
            if w:
                return int(w), f"policy:{k}"
            if k == "ollama" or provider == "ollama":
                return int(policy.ollama_default_window), "ollama_default"
    if provider == "ollama":
        return int(policy.ollama_default_window), "ollama_default"
    return int(policy.default_window), "default"
