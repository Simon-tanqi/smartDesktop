"""阶段 2：工具结果信封。

在请求发往 LLM 之前，对 conversation_messages 中 role=tool 的超大消息：
1. 原始内容完整写入 ArtifactStore（幂等 artifact_id）；
2. 用紧凑信封替换送给模型的内容（摘要 + key_facts + preview + artifact_id + 截断标记 + 取回指引）；
3. 不修改引擎持有的原始 conversation_messages（检查点/会话库仍保存全量原文）。

模型需要更多内容时调用 read_artifact(artifact_id, offset, limit) 分页读取。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from .artifacts import ArtifactStore
from .budget import Tier, resolve_tier
from .policy import ContextPolicy, load_policy, resolve_window
from .token_counter import TokenCounter, make_counter

# 进入 key_facts 的“小字段”白名单（其它大字段进 preview 并会被截断）
_FACT_KEYS = (
    "success", "message", "columns", "total_rows", "total_rows_returned", "header_row",
    "header_auto_detected", "rows_returned", "truncated", "next_cursor", "offset",
    "file_path", "output_file", "output_path", "rows", "rows_written", "shape",
    "chart_sheet", "file_size", "slide_count", "formula", "warnings", "already_loaded",
)


def _last_user_message(messages: List[Dict[str, Any]]) -> str:
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content", "")
            return c if isinstance(c, str) else str(c)
    return ""


def _shrink(value: Any, depth: int = 0, max_str: int = 160, max_list: int = 5) -> Any:
    if depth > 3:
        return "…"
    if isinstance(value, str):
        return value if len(value) <= max_str else value[:max_str] + f"…(+{len(value) - max_str}字)"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        items = [_shrink(x, depth + 1, max_str, max_list) for x in value[:max_list]]
        if len(value) > max_list:
            items.append(f"…(+{len(value) - max_list}项)")
        return items
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for i, (k, v) in enumerate(value.items()):
            if i >= 12:
                out["…"] = f"(+{len(value) - 12}字段)"
                break
            out[str(k)] = _shrink(v, depth + 1, max_str, max_list)
        return out
    return str(value)[:max_str]


def _preview_text(raw: str, data: Any) -> Tuple[str, Dict[str, Any]]:
    """从工具结果里提取紧凑的 key_facts 与 preview 文本。"""
    facts: Dict[str, Any] = {}
    preview = ""
    if isinstance(data, dict):
        for k in _FACT_KEYS:
            if k in data:
                facts[k] = _shrink(data[k])
        if isinstance(data.get("data"), list):
            rows = data["data"]
            facts["data_rows_in_message"] = len(rows)
            facts["preview_rows"] = _shrink(rows[:2])
            rest = {k: v for k, v in data.items() if k not in _FACT_KEYS and k != "data"}
            preview = json.dumps(_shrink(rest), ensure_ascii=False, default=str) if rest else ""
        else:
            rest = {k: v for k, v in data.items() if k not in _FACT_KEYS}
            if rest:
                preview = json.dumps(_shrink(rest), ensure_ascii=False, default=str)
    elif isinstance(data, list):
        facts["items_in_message"] = len(data)
        facts["preview_rows"] = _shrink(data[:2])
    elif isinstance(data, str):
        preview = data[:300]
    else:
        preview = raw[:300]
    return preview, facts


def build_envelope(tool_name: str, raw: str, artifact_id: str, counter: TokenCounter,
                   cap_tokens: int, original_tokens: Optional[int] = None) -> str:
    """构造不超过 cap_tokens 的紧凑 JSON 信封字符串。"""
    data = None
    try:
        data = json.loads(raw)
    except Exception:
        data = None

    facts: Dict[str, Any] = {}
    preview = ""
    if isinstance(data, dict):
        facts["success"] = bool(data.get("success", True))
        summary = str(data.get("message") or data.get("summary") or "").strip()
    else:
        facts["success"] = True
        summary = ""
    if not summary:
        summary = f"工具 {tool_name} 返回了 {len(raw)} 字符的较大结果，完整内容已保存为 artifact"
    p, f = _preview_text(raw, data)
    facts.update(f)
    preview = p

    env: Dict[str, Any] = {
        "_context_envelope": True,
        "success": facts.get("success", True),
        "summary": summary[:240],
        "key_facts": facts,
        "preview": preview,
        "artifact_id": artifact_id,
        "truncated": True,
        "original_chars": len(raw),
        "original_tokens_est": original_tokens,
        "hint": (f"结果过大已压缩为信封。完整内容请调用 "
                 f"read_artifact(artifact_id='{artifact_id}', offset=0, limit=50) 分页读取；"
                 f"需要汇总/筛选时优先用对应工具聚合，不必读取全部明细。"),
    }
    text = json.dumps(env, ensure_ascii=False, default=str)

    # 逐步收缩 preview / 事实，保证信封本身不超过 cap
    limit = len(env["preview"]) if isinstance(env["preview"], str) else 0
    while counter.count_text(text) > cap_tokens and limit > 80:
        limit = max(80, limit // 2)
        env["preview"] = env["preview"][:limit] + "…" if isinstance(env["preview"], str) else ""
        text = json.dumps(env, ensure_ascii=False, default=str)
    if counter.count_text(text) > cap_tokens:
        env.pop("preview", None)
        env["key_facts"] = {k: v for k, v in env.get("key_facts", {}).items()
                           if k not in ("warnings", "preview_rows")}
        text = json.dumps(env, ensure_ascii=False, default=str)
    if counter.count_text(text) > cap_tokens:
        env = {
            "_context_envelope": True,
            "success": bool(env.get("success", True)),
            "summary": str(env.get("summary", ""))[:80],
            "artifact_id": artifact_id,
            "truncated": True,
            "hint": f"完整结果请调用 read_artifact(artifact_id='{artifact_id}', offset=0, limit=50) 读取。",
        }
        text = json.dumps(env, ensure_ascii=False, default=str)
    return text


def apply_envelopes(messages: List[Dict[str, Any]], *, session_id: str = "",
                    provider: str = "", model: str = "",
                    model_config: Optional[Dict[str, Any]] = None,
                    policy: Optional[ContextPolicy] = None,
                    tier: Any = None, route_level: Optional[str] = None,
                    user_message: str = "", counter: Optional[TokenCounter] = None,
                    store: Optional[ArtifactStore] = None,
                    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """返回 (新消息列表, 统计)。不修改入参消息列表/消息对象。"""
    policy = policy or load_policy()
    counter = counter or make_counter(policy)
    store = store or ArtifactStore()
    window, _src = resolve_window(policy, provider, model, model_config)

    tier_enum: Optional[Tier] = None
    if isinstance(tier, Tier):
        tier_enum = tier
    elif isinstance(tier, str):
        try:
            tier_enum = Tier(tier)
        except ValueError:
            tier_enum = None
    if tier_enum is None:
        tier_enum = resolve_tier(route_level, user_message or _last_user_message(messages or []), window)
    spec = policy.tiers.get(tier_enum.value)
    cap = int(spec.per_result_tokens) if spec is not None else 1200
    cap = max(200, cap)

    out: List[Dict[str, Any]] = []
    stats: List[Dict[str, Any]] = []
    for idx, m in enumerate(messages or []):
        if not (isinstance(m, dict) and m.get("role") == "tool"):
            out.append(m)
            continue
        content = m.get("content")
        if not isinstance(content, str) or not content:
            out.append(m)
            continue
        try:
            parsed = json.loads(content)
            if isinstance(parsed, dict) and parsed.get("_context_envelope") is True:
                out.append(m)
                continue
        except Exception:
            pass
        before = counter.count_text(content)
        if before <= cap:
            out.append(m)
            continue
        tool_name = m.get("name") or "unknown"
        tool_call_id = str(m.get("tool_call_id") or f"idx_{idx}")
        try:
            aid = store.make_id(str(session_id or ""), tool_call_id, content)
            store.save(content, session_id=str(session_id or ""), tool_name=tool_name,
                       tool_call_id=tool_call_id, artifact_id=aid)
            env_text = build_envelope(tool_name, content, aid, counter, cap, before)
        except Exception:
            out.append(m)
            continue
        new_m = dict(m)
        new_m["content"] = env_text
        out.append(new_m)
        stats.append({
            "index": idx, "tool": tool_name, "tool_call_id": tool_call_id,
            "artifact_id": aid, "before_tokens": before,
            "after_tokens": counter.count_text(env_text),
        })
    return out, stats
