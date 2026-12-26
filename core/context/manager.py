"""ContextBudgetManager：水位线驱动的上下文裁剪流水线（阶段 4）。

prepare() 在每次 LLM 调用前对消息副本执行：
1. 工具结果信封（超大结果 → artifact + 紧凑信封）
2. TaskState 注入（首次 system 消息尾部追加 [TASK_STATE]，简单任务不注入）
3. 水位线裁剪：
   - soft（≥60%）：旧轮次工具结果老化成 gist（原文入 artifact）
   - hard（≥80%）或 projected 超出 max_allowed：把最旧的已完成轮次组做确定性结构化摘要（[历史摘要]）
   - emergency（≥92%）：继续摘要/丢弃最旧摘要
4. 不变量校验：tool_calls 与 tool 消息配对不被破坏；失败则回滚到原始副本
不修改调用方传入的原始消息列表。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .artifacts import ArtifactStore
from .budget import Tier, compute_budget, resolve_tier, watermark_state
from .envelope import apply_envelopes, build_envelope
from .policy import ContextPolicy, load_policy, resolve_window
from .task_state import TaskState
from .token_counter import TokenCounter, make_counter


@dataclass
class PreparedContext:
    messages: List[Dict[str, Any]]
    report: Dict[str, Any] = field(default_factory=dict)
    actions: List[str] = field(default_factory=list)


def _last_user_message(messages: List[Dict[str, Any]]) -> str:
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content", "")
            return c if isinstance(c, str) else str(c)
    return ""


def _is_summary_message(m: Dict[str, Any]) -> bool:
    if not isinstance(m, dict) or m.get("role") != "system":
        return False
    c = m.get("content", "")
    return isinstance(c, str) and (c.startswith("[历史摘要]") or c.startswith("[上下文压缩]"))


def _split_units(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把消息切成不可分割的单元：assistant(tool_calls)+后继全部 tool 消息为一个单元。"""
    units: List[Dict[str, Any]] = []
    i = 0
    n = len(messages or [])
    while i < n:
        m = messages[i]
        tcs = m.get("tool_calls") if isinstance(m, dict) else None
        if isinstance(m, dict) and m.get("role") == "assistant" and isinstance(tcs, list) and tcs:
            group = [m]
            j = i + 1
            while j < n and isinstance(messages[j], dict) and messages[j].get("role") == "tool":
                group.append(messages[j])
                j += 1
            units.append({"messages": group, "kind": "tool_group"})
            i = j
        else:
            units.append({"messages": [m], "kind": "single"})
            i += 1
    return units


def _flatten_units(units: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for u in units:
        out.extend(u["messages"])
    return out


def _verify_pairing(messages: List[Dict[str, Any]]) -> bool:
    """校验 assistant(tool_calls) 与紧随的 tool 消息一一配对，无孤立 tool。"""
    msgs = messages or []
    i = 0
    n = len(msgs)
    while i < n:
        m = msgs[i]
        if not isinstance(m, dict):
            i += 1
            continue
        if m.get("role") == "tool":
            return False
        tcs = m.get("tool_calls")
        if m.get("role") == "assistant" and isinstance(tcs, list) and tcs:
            ids = {str(tc.get("id")) for tc in tcs if isinstance(tc, dict) and tc.get("id")}
            j = i + 1
            seen = set()
            while j < n and isinstance(msgs[j], dict) and msgs[j].get("role") == "tool":
                tid = str(msgs[j].get("tool_call_id") or "")
                if tid not in ids:
                    return False
                seen.add(tid)
                j += 1
            # 原始历史可能缺失某个 tool 结果；仅当原始就完整时才强制要求全部匹配
            if seen and not seen.issubset(ids):
                return False
            i = j
        else:
            i += 1
    return True


def _pin_units(units: List[Dict[str, Any]], recent_groups: int) -> List[bool]:
    pinned = [False] * len(units)
    for idx, u in enumerate(units):
        if any(isinstance(m, dict) and m.get("role") == "system" for m in u["messages"]):
            pinned[idx] = True
    def _has_user(u):
        return any(isinstance(m, dict) and m.get("role") == "user" for m in u["messages"])
    first_user = next((i for i, u in enumerate(units) if _has_user(u)), None)
    last_user = next((i for i in range(len(units) - 1, -1, -1) if _has_user(units[i])), None)
    if first_user is not None:
        pinned[first_user] = True
    if last_user is not None:
        pinned[last_user] = True
    count = 0
    for idx in range(len(units) - 1, -1, -1):
        if any(isinstance(m, dict) and m.get("role") == "system" for m in units[idx]["messages"]):
            continue
        pinned[idx] = True
        count += 1
        if count >= max(1, int(recent_groups or 1)):
            break
    return pinned


def _summarize_units(units: List[Dict[str, Any]], counter: TokenCounter, cap_tokens: int = 400) -> Dict[str, Any]:
    """确定性结构化摘要（不调 LLM）：保留工具步骤、关键事实、产物、用户备注。"""
    done: List[str] = []
    facts: Dict[str, Any] = {}
    artifacts: Dict[str, str] = {}
    notes: List[str] = []
    for u in units:
        for m in u.get("messages") or []:
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            content = m.get("content", "")
            if role == "user" and isinstance(content, str) and content.strip():
                notes.append(content.strip()[:60])
            elif role == "tool":
                data: Dict[str, Any] = {}
                if isinstance(content, str):
                    try:
                        p = json.loads(content)
                        if isinstance(p, dict):
                            data = p
                    except Exception:
                        data = {}
                name = str(m.get("name") or data.get("tool") or "?")
                if data.get("_context_envelope") or data.get("_context_gist"):
                    ok = data.get("success", True)
                    summ = str(data.get("summary") or data.get("message") or "")[:50]
                    done.append(f"{name}: {'ok' if ok else 'fail'} {summ}".strip())
                    aid = data.get("artifact_id")
                    if aid:
                        artifacts[str(aid)] = name
                    kf = data.get("key_facts")
                    if isinstance(kf, dict):
                        for k, v in kf.items():
                            if len(facts) < 10 and isinstance(v, (str, int, float, bool)) and k != "success":
                                facts[str(k)] = v[:40] if isinstance(v, str) else v
                elif data.get("success") is True:
                    done.append(f"{name}: ok")
    data_out = {
        "done": done[-8:],
        "key_facts": facts,
        "artifacts": artifacts,
        "user_notes": notes[-3:],
    }
    text = "[历史摘要] " + json.dumps(data_out, ensure_ascii=False, default=str)
    if counter.count_text(text) > cap_tokens:
        # 逐级收缩
        while counter.count_text("[历史摘要] " + json.dumps(data_out, ensure_ascii=False, default=str)) > cap_tokens:
            if len(data_out["done"]) > 1:
                data_out["done"] = data_out["done"][-max(1, len(data_out["done"]) // 2):]
            elif len(data_out["key_facts"]) > 2:
                data_out["key_facts"] = dict(list(data_out["key_facts"].items())[:max(2, len(data_out["key_facts"]) // 2)])
            elif len(data_out["artifacts"]) > 1:
                data_out["artifacts"] = dict(list(data_out["artifacts"].items())[:max(1, len(data_out["artifacts"]) // 2)])
            elif data_out["user_notes"]:
                data_out["user_notes"] = data_out["user_notes"][-1:]
            else:
                break
        text = "[历史摘要] " + json.dumps(data_out, ensure_ascii=False, default=str)
    return {"role": "system", "content": text}


class ContextBudgetManager:
    def __init__(self, policy: Optional[ContextPolicy] = None,
                 counter: Optional[TokenCounter] = None,
                 store: Optional[ArtifactStore] = None,
                 enabled: bool = True):
        self.policy = policy or load_policy()
        self.counter = counter or make_counter(self.policy)
        self.store = store
        self.enabled = enabled

    def _count(self, msgs, tools_param):
        total, system, history = self.counter.count_messages_split(msgs)
        tools_t = self.counter.count_tools(tools_param)
        return system + tools_t + history, system, tools_t, history

    def prepare(self, messages: List[Dict[str, Any]], tools_param: Any, *,
                session_id: str = "", provider: str = "", model: str = "",
                model_config: Optional[Dict[str, Any]] = None,
                tier: Any = None, route_level: Optional[str] = None,
                user_message: str = "") -> PreparedContext:
        policy = self.policy
        counter = self.counter
        store = self.store or ArtifactStore()
        orig = list(messages or [])
        actions: List[str] = []
        window, window_source = resolve_window(policy, provider, model, model_config)

        tier_enum: Optional[Tier] = None
        if isinstance(tier, Tier):
            tier_enum = tier
        elif isinstance(tier, str):
            try:
                tier_enum = Tier(tier)
            except ValueError:
                tier_enum = None
        if tier_enum is None:
            tier_enum = resolve_tier(route_level, user_message or _last_user_message(orig), window)
        spec = policy.tiers.get(tier_enum.value)
        output_reserve = int(spec.output_reserve) if spec is not None else 4096
        if tier_enum == Tier.T0_RULE:
            output_reserve = 0
        output_reserve = min(output_reserve, max(0, window // 2))
        recent_groups = int(spec.history_groups) if spec is not None else 3
        per_result_cap = int(spec.per_result_tokens) if spec is not None else 1200

        before_tokens, _s, _t, _h = self._count(orig, tools_param)

        # 1) 工具结果信封（只处理超 per_result_cap 的单条）
        msgs, env_stats = apply_envelopes(
            orig, session_id=session_id, provider=provider, model=model,
            model_config=model_config, policy=policy, tier=tier_enum,
            route_level=route_level, user_message=user_message,
            counter=counter, store=store,
        )
        if env_stats:
            actions.append(f"envelope:{len(env_stats)}")

        # 2) TaskState（结构性信息才注入）
        task_state = TaskState.from_messages(msgs)
        task_state_injected = False
        if task_state.meaningful():
            ts_text = task_state.to_message_text(counter, max_tokens=600)
            sys_idx = next((i for i, m in enumerate(msgs) if isinstance(m, dict) and m.get("role") == "system"), None)
            if sys_idx is not None:
                nm = dict(msgs[sys_idx])
                cur = str(nm.get("content", ""))
                if "[TASK_STATE]" not in cur:
                    nm["content"] = cur + "\n\n" + ts_text
                    msgs[sys_idx] = nm
                    task_state_injected = True

        input_t, sys_t, tools_t, hist_t = self._count(msgs, tools_param)
        budget = compute_budget(window, output_reserve, sys_t + tools_t, policy)
        max_allowed = budget.max_allowed
        verified_orig = _verify_pairing(orig)

        # 3) 水位线循环
        for _ in range(30):
            input_t, sys_t, tools_t, hist_t = self._count(msgs, tools_param)
            state = watermark_state(input_t, window, policy)
            projected = input_t + output_reserve
            fits = projected <= max_allowed
            if fits and state == "normal":
                break
            units = _split_units(msgs)
            pinned = _pin_units(units, recent_groups)

            # soft/hard: 先老化旧轮次的工具结果（任何未 pinned 的 tool_group）
            aged = 0
            if state in ("soft", "hard", "emergency") or not fits:
                for idx, u in enumerate(units):
                    if pinned[idx] or u["kind"] != "tool_group":
                        continue
                    new_msgs = []
                    changed = False
                    for m in u["messages"]:
                        if isinstance(m, dict) and m.get("role") == "tool":
                            content = m.get("content")
                            if isinstance(content, str) and content:
                                try:
                                    pj = json.loads(content)
                                    already = isinstance(pj, dict) and (pj.get("_context_envelope") or pj.get("_context_gist"))
                                except Exception:
                                    already = False
                                if not already and counter.count_text(content) > 80:
                                    tool_name = m.get("name") or "unknown"
                                    cid = str(m.get("tool_call_id") or f"idx_{idx}")
                                    try:
                                        aid = store.make_id(session_id, cid, content)
                                        store.save(content, session_id=session_id, tool_name=tool_name,
                                                   tool_call_id=cid, artifact_id=aid)
                                        gist = build_envelope(tool_name, content, aid, counter,
                                                              cap_tokens=min(240, max(120, per_result_cap // 4)),
                                                              original_tokens=counter.count_text(content))
                                        nm = dict(m)
                                        nm["content"] = gist
                                        new_msgs.append(nm)
                                        changed = True
                                        continue
                                    except Exception:
                                        pass
                        new_msgs.append(m)
                    if changed:
                        u["messages"] = new_msgs
                        aged += 1
                if aged:
                    actions.append(f"age:{aged}")
                    msgs = _flatten_units(units)
                    continue

            if fits and state == "soft":
                # soft 水位只做老化，不摘要
                break

            # hard/emergency 或仍超限：摘要最旧的非 pinned 单元（每次最多 3 个）
            candidates = [i for i, u in enumerate(units) if not pinned[i]]
            if candidates:
                batch_idx = candidates[:min(3, len(candidates))]
                batch = [units[i] for i in batch_idx]
                cap = 300 if tier_enum in (Tier.T1_SIMPLE, Tier.T2_STANDARD) else 500
                summary_msg = _summarize_units(batch, counter, cap_tokens=cap)
                new_units = []
                inserted = False
                for i, u in enumerate(units):
                    if i in batch_idx:
                        if not inserted:
                            new_units.append({"messages": [summary_msg], "kind": "summary"})
                            inserted = True
                        continue
                    new_units.append(u)
                msgs = _flatten_units(new_units)
                actions.append(f"summarize:{len(batch)}")
                continue

            # 无候选：尝试丢弃最旧的摘要消息（保留至少一条）
            summary_units = [i for i, u in enumerate(units) if u["kind"] == "single" and _is_summary_message(u["messages"][0])]
            if len(summary_units) > 1:
                drop_i = summary_units[0]
                msgs = [m for i, u in enumerate(units) if i != drop_i for m in u["messages"]]
                actions.append("drop_old_summary")
                continue

            # 无法继续裁剪（固定开销 system+tools+output_reserve 已超限）
            break

        # 4) 不变量校验；失败回滚
        verified_after = _verify_pairing(msgs)
        invariants_ok = True
        if verified_orig and not verified_after:
            msgs = list(orig)
            actions.append("verify_failed_rollback")
            invariants_ok = False

        final_t, sys_t, tools_t, hist_t = self._count(msgs, tools_param)
        final_state = watermark_state(final_t, window, policy)
        projected = final_t + output_reserve
        report = {
            "mode": "v2",
            "window": window,
            "window_source": window_source,
            "tier": tier_enum.value,
            "output_reserve": output_reserve,
            "max_allowed": budget.max_allowed,
            "safety_margin": budget.safety_margin,
            "before_tokens": before_tokens,
            "after_tokens": final_t,
            "saved_tokens": max(0, before_tokens - final_t),
            "system_tokens": sys_t,
            "tools_schema_tokens": tools_t,
            "history_tokens": hist_t,
            "input_tokens": final_t,
            "projected_total": projected,
            "watermark": final_state,
            "over_budget": projected > max_allowed,
            "actions": actions,
            "task_state_injected": task_state_injected,
            "summary_messages": sum(1 for m in msgs if _is_summary_message(m)),
            "message_count_before": len(orig),
            "message_count_after": len(msgs),
            "invariants_ok": invariants_ok,
        }
        return PreparedContext(messages=msgs, report=report, actions=actions)
