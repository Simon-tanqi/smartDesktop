"""工具注册中心：统一工具注册、技能域加载与系统提示词构建。"""
import os
import threading
import yaml
from pathlib import Path
import json

TOOL_REGISTRY = {}
_PROMPT_CACHE: dict = {}

_SESSION_DOMAINS: dict[str, set] = {}
# RLock：支持同一线程在持有锁期间的安全重入，避免 future 因嵌套调用 get_session_domains
# 等场景而触发死锁。所有 with _SESSION_DOMAINS_LOCK: 临界区已极短，RLock 开销可忽略。
_SESSION_DOMAINS_LOCK = threading.RLock()

PROMPTS_DIR = Path(__file__).parent.parent / "prompts"
TOOLS_CONFIG_PATH = PROMPTS_DIR / "tools.yaml"

AGENT_SKILLS_DIR = Path(__file__).parent.parent / "agent_skills"
AGENT_TOOLS_YAML = AGENT_SKILLS_DIR / "agent_tools.yaml"

# 域 → 技能提示词文件名映射。
# tools.yaml 中的域名与 prompts/skills/ 下的文件名历史上不完全一致
# （如 code_dev 对应 code_generate.md），此处显式声明，避免技能提示词静默丢失。
# 未收录的域按同名文件查找。
DOMAIN_SKILL_MAP = {
    "code_dev": "code_generate",
    "excel_analyze": "data_excel",
    "system_basic": "system_config",
    "system_high_risk": "system_config",
}


def path_params(*params):
    """标记函数参数为路径参数（供工具注册中心识别路径类参数）"""
    def decorator(func):
        """装饰器：为函数标记路径参数"""
        func._path_params = list(params)
        return func
    return decorator


def register_tool(func=None, *, timeout=60):
    """注册工具到全局注册表，支持直接装饰或带参装饰两种用法"""
    if func is not None:
        TOOL_REGISTRY[func.__name__] = {
            "function": func,
            "description": func.__doc__.strip() if func.__doc__ else "无描述",
            "parameters": {},
            "timeout": timeout,
            "_needs_registration": True
        }
        return func
    
    def decorator(fn):
        """装饰器：将函数注册到全局工具注册表"""
        TOOL_REGISTRY[fn.__name__] = {
            "function": fn,
            "description": fn.__doc__.strip() if fn.__doc__ else "无描述",
            "parameters": {},
            "timeout": timeout,
            "_needs_registration": True
        }
        return fn
    
    return decorator


from . import file_tools
from . import word_tools
from . import ppt_tools
from . import system_tools
from . import code_tools
from . import search_tools
from . import gui_tools
from . import web_download
from . import artifact_tools
try:
    from core.tool_data_provider import tool_data_provider
except ImportError as e:
    raise ImportError(
        f"无法导入 tool_data_provider 模块，请确保 core.tool_data_provider 已正确安装。"
        f"原始错误: {e}"
    ) from e

# Prompt 缓存锁（RLock 防重入，_load_prompt 可能在 _try_inject_skill 内部被嵌套调用）
_PROMPT_CACHE_LOCK = threading.RLock()

def _ensure_tool_registration(): 
    """惰性初始化：确保所有注册工具已通过 tool_data_provider 注册。
    
    TOOL_REGISTRY 仅作临时存储，最终以 tool_data_provider 为准。
    调用此函数后，TOOL_REGISTRY 中的 _needs_registration 标记被清除，
    后续工具查找应优先从 tool_data_provider 获取完整 schema。
    """
    registered_count = 0
    for name, tool_info in TOOL_REGISTRY.items():
        if tool_info.get("_needs_registration"):
            func = tool_info["function"]
            result = tool_data_provider.register_tool(func, timeout=tool_info["timeout"])
            tool_info.update(result)
            tool_info["_needs_registration"] = False
            registered_count += 1


def add_domain_to_session(session_id: str, domain: str):
    """建立会话与技能域的关联"""
    with _SESSION_DOMAINS_LOCK:
        if session_id not in _SESSION_DOMAINS:
            _SESSION_DOMAINS[session_id] = set()
        _SESSION_DOMAINS[session_id].add(domain)


def get_session_domains(session_id: str) -> set:
    """获取会话已加载的技能域集合副本"""
    with _SESSION_DOMAINS_LOCK:
        return _SESSION_DOMAINS.get(session_id, set()).copy()


def clear_session_domains(session_id: str):
    """清空会话已加载的技能域集合"""
    with _SESSION_DOMAINS_LOCK:
        if session_id in _SESSION_DOMAINS:
            del _SESSION_DOMAINS[session_id]


@register_tool(timeout=30)
def load_domain_skills(domain: str, reason: str, session_id: str) -> str:
    """按需加载某个技能域的全部工具。当当前可用工具无法完成用户任务时调用此工具。

    Args:
        domain: 要加载的技能域名，如 "excel_analyze", "file_tools", "system_tools"
        reason: 为什么需要加载此域（简述用户需求）
        session_id: 当前会话ID（必填）

    Returns:
        加载结果，成功后下一轮将获得该域的全部工具
    """
    import json
    
    if not session_id:
        return json.dumps({
            "success": False,
            "message": "session_id 为必填参数，请提供当前会话ID"
        }, ensure_ascii=False)
    
    _ensure_tool_registration()
    
    # 从 tool_data_provider 动态获取所有注册域（避免 tools.yaml 与硬编码不同步）
    supported_domains = tool_data_provider.get_all_domains()
    
    if domain not in supported_domains:
        return json.dumps({
            "success": False,
            "message": f"不支持的域 '{domain}'。支持的域: {', '.join(sorted(supported_domains))}"
        }, ensure_ascii=False)
    
    # 检查是否已加载该域（避免重复加载）
    existing_domains = get_session_domains(session_id)
    if domain in existing_domains:
        return json.dumps({
            "success": True,
            "message": f"ℹ️ '{domain}' 域已在当前会话中加载，无需重复加载。",
            "domain": domain,
            "already_loaded": True
        }, ensure_ascii=False)
    
    try:
        add_domain_to_session(session_id, domain)
        
        domain_tools = tool_data_provider.get_domain_tools(domain)
        
        tools_list = ", ".join(domain_tools[:3])
        if len(domain_tools) > 3:
            tools_list += f" 等{len(domain_tools)}个工具"
        
        return json.dumps({
            "success": True,
            "message": f"✅ 已成功加载 '{domain}' 域技能。\n\n"
                      f"📋 加载原因: {reason}\n"
                      f"🛠️  新增工具: {tools_list if domain_tools else '无特殊工具'}\n\n"
                      f"💡 下一轮对话你将获得该域的全部工具，请继续完成任务。",
            "domain": domain,
            "tools": domain_tools
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({
            "success": False,
            "message": f"加载域失败: {str(e)}"
        }, ensure_ascii=False)


@register_tool(timeout=30)
def tool_load_schema(session_id: str, tool_name: str) -> str:
    """按需加载某个工具的完整参数 schema。"""
    # 从注册表中找到对应工具，返回完整 JSON schema
    tool = _find_tool_in_registry(tool_name)
    if not tool:
        return f"未找到工具: {tool_name}"
    # 统一注册中心视图字段为 params（与 build_api_tools_param 数据源一致），
    # 降级路径（TOOL_REGISTRY）使用 parameters，两者兼容
    params = tool.get("params") or tool.get("parameters") or {}
    return json.dumps(params, ensure_ascii=False, indent=2)
    
def _find_tool_in_registry(tool_name: str) -> dict | None:
    """从 TOOL_REGISTRY 中查找工具，优先从 tool_data_provider 获取完整 schema。"""
    # 确保所有工具已注册后再查找，避免返回不完整的 schema
    _ensure_tool_registration()
    # 优先从 tool_data_provider 获取（与 build_tools_param 数据源一致）
    tool = tool_data_provider.get_tool(tool_name)
    if tool:
        return tool
    # 降级到 TOOL_REGISTRY（仅当 tool_data_provider 中不存在时使用）
    return TOOL_REGISTRY.get(tool_name)

@register_tool(timeout=30)
def ask_user_clarification(question: str, options: list = None, **kwargs):
    """
    向用户发起澄清式提问。仅当用户指令存在多种合理理解、需要用户选择时使用。

    Args:
        question: 向用户展示的问题
        options: 候选选项列表（可选）

    确认 token 由 react_engine Path B 流程管理：首次调用返回 confirmation_required，
    用户确认后引擎带 confirmation_token 重调，本工具校验通过后返回 success。
    """
    import json
    from core.confirmation_manager import confirmation_manager
    confirmation_token = kwargs.get("confirmation_token") or ""

    if confirmation_token:
        # 确认通过后的重调：校验一次性 token（存于统一 confirmation_manager）
        pending = confirmation_manager.pop_confirmation(confirmation_token)
        if not pending:
            return json.dumps({
                "success": False,
                "message": "确认令牌无效或已过期，请重新发起澄清"
            }, ensure_ascii=False)
        return json.dumps({
            "success": True,
            "message": "用户已确认",
            "clarification": pending.get("command", question),
        }, ensure_ascii=False)

    token = confirmation_manager.create_confirmation(question)
    return json.dumps({
        "success": False,
        "message": "需要用户确认",
        "confirmation_required": True,
        "confirmation_token": token,
        "title": "操作确认",
        "command": question,
        "details": {"问题": question, "选项": options if options else []}
    }, ensure_ascii=False)


def match_domains(user_input: str) -> list[str]:
    """匹配用户输入命中的技能域列表"""
    return tool_data_provider.match_domains(user_input)


def match_persona(user_input: str) -> str | None:
    """匹配用户输入命中的角色模式"""
    return tool_data_provider.match_persona(user_input)


def get_skill_prompt(domain: str) -> str:
    """读取技能域提示词文本，带 mtime 缓存"""
    # 域名与文件名不一致时走显式映射，否则按同名查找
    skill_name = DOMAIN_SKILL_MAP.get(domain, domain)
    path = PROMPTS_DIR / f"skills/{skill_name}.md"
    if not path.exists():
        path = AGENT_SKILLS_DIR / f"skills/{skill_name}.md"
    
    if not path.exists():
        return ""
    
    mtime = path.stat().st_mtime
    # 缓存键包含完整路径，避免同名文件冲突
    cache_key = f"_file_skills_{str(path)}_{mtime}"
    with _PROMPT_CACHE_LOCK:
        if cache_key in _PROMPT_CACHE:
            return _PROMPT_CACHE[cache_key]
    
    text = path.read_text(encoding="utf-8").strip()
    with _PROMPT_CACHE_LOCK:
        _PROMPT_CACHE[cache_key] = text
    return text

def remove_domain_from_session(session_id: str, domain: str):
    """从会话中移除指定技能域"""
    with _SESSION_DOMAINS_LOCK:
        if session_id in _SESSION_DOMAINS:
            _SESSION_DOMAINS[session_id].discard(domain)

def _prompt_token_counter():
    """上下文预算阶段3：借用 core.context 的新估算器做提示词预算。"""
    try:
        from core.context.token_counter import TokenCounter
        return TokenCounter()
    except Exception:
        return None


def _truncate_by_tokens(text: str, max_tokens: int, counter=None) -> str:
    """按 token 上限截断文本并附截断标记。"""
    if not text or max_tokens <= 0:
        return ""
    if counter is None:
        return text[:max(0, int(max_tokens)) * 4]
    if counter.count_text(text) <= max_tokens:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if counter.count_text(text[:mid]) <= max_tokens:
            lo = mid
        else:
            hi = mid - 1
    cut = text[:lo].rstrip()
    return (cut + "\n…（内容已按预算截断）") if cut else ""


def _select_task_hints(domains, counter=None, budget_tokens: int = 800) -> str:
    """P1 任务类型附加提示：按已加载域从 prompts/task_hints.yaml 选择并限预算。"""
    if not domains:
        return ""
    path = PROMPTS_DIR / "task_hints.yaml"
    if not path.exists():
        return ""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return ""
    loaded = set(domains or [])
    picked = []
    for _name, item in (data.get("hints") or {}).items():
        if not isinstance(item, dict):
            continue
        if any(d in loaded for d in (item.get("domains") or [])):
            text = str(item.get("text") or "").strip()
            if text:
                picked.append(text)
    if not picked:
        return ""
    text = "\n".join(picked)
    if counter is not None and counter.count_text(text) > budget_tokens:
        text = _truncate_by_tokens(text, budget_tokens, counter)
    return "## 任务要点\n" + text


def _load_skill_prompts_budgeted(domains, counter=None, budget_tokens: int = 1500) -> list[str]:
    """P2 领域技能提示词：去重 + 按预算截断（均分给各域）。"""
    if not domains or budget_tokens <= 0:
        return []
    seen = set()
    items = []
    for d in domains:
        sp = get_skill_prompt(d)
        if sp and sp not in seen:
            seen.add(sp)
            items.append((d, sp))
    if not items:
        return []
    if counter is not None and sum(counter.count_text(sp) for _, sp in items) > budget_tokens:
        per = max(60, (budget_tokens - 24 * len(items)) // len(items))
        out = []
        for d, sp in items:
            cut = _truncate_by_tokens(sp, per, counter)
            if cut:
                out.append(f"## 技能域：{d}\n{cut}")
        return out
    return [f"## 技能域：{d}\n{sp}" for d, sp in items]


def _domain_catalog_line(loaded=None, counter=None) -> str:
    """工具目录：只列出尚未加载的域（避免与 tools schema 重复渲染工具描述）。"""
    try:
        all_domains = sorted(tool_data_provider.get_all_domains())
    except Exception:
        return ""
    loaded_set = set(loaded or [])
    unloaded = [d for d in all_domains if d not in loaded_set]
    if not unloaded:
        return ""
    line = "可按需通过 load_domain_skills 加载的工具域：" + ", ".join(unloaded)
    if counter is not None and counter.count_text(line) > 150:
        line = _truncate_by_tokens(line, 150, counter)
    return line


def _build_legacy_system_prompt(domains, persona_mode) -> str:
    """旧版全量提示词（CONTEXT_PROMPT_LAYER=legacy 回退用）。"""
    core_prompt = _load_prompt("legacy/core.md") or _load_prompt("core.md")
    output_prompt = _load_prompt("legacy/output.md") or _load_prompt("output.md")
    safety_prompt = _load_prompt("legacy/safety.md") or _load_prompt("safety.md")
    tool_list = tool_data_provider.build_system_prompt_tool_list(domains)
    persona_prompt = _load_prompt(f"modes/{persona_mode}.md") if persona_mode else ""
    skill_prompts = [sp for d in (domains or []) if (sp := get_skill_prompt(d))]
    parts = [p for p in (core_prompt, safety_prompt, output_prompt) if p]
    parts.extend(skill_prompts)
    if tool_list:
        parts.append(tool_list)
    if persona_prompt:
        parts.append(f"## 角色模式：{persona_mode}\n{persona_prompt}")
    return "\n\n---\n\n".join(parts)


def _build_slim_system_prompt(domains=None, persona_mode=None, tier=None) -> str:
    """新版分层瘦身提示词：P0 静态核心 + P1 任务要点 + P2 技能域（按预算） + 域目录。"""
    domains = list(domains or [])
    counter = _prompt_token_counter()
    core_prompt = _load_prompt("core.md")
    if not core_prompt:
        print("[WARN] core.md 为空或不存在")
    safety_prompt = _load_prompt("safety.md")
    output_prompt = _load_prompt("output.md")

    tier_name = tier or ("T3_COMPLEX" if len(set(domains)) >= 2 else "T2_STANDARD")
    system_budget, skill_budget = 5000, 1500
    try:
        from core.context.policy import load_policy
        spec = load_policy().tiers.get(tier_name)
        if spec is not None:
            system_budget = int(spec.system_budget or 5000)
            skill_budget = int(spec.skill_budget or 1500)
    except Exception:
        pass

    p0 = "\n\n---\n\n".join(p for p in (core_prompt, safety_prompt, output_prompt) if p)
    p0_cap = max(800, min(2000, system_budget - 1200))
    if counter is not None and counter.count_text(p0) > p0_cap:
        p0 = _truncate_by_tokens(p0, p0_cap, counter)

    used = counter.count_text(p0) if counter is not None else 0
    hints = _select_task_hints(domains, counter, min(800, max(0, system_budget - used)))
    used += counter.count_text(hints) if counter is not None else 0
    effective_skill_budget = min(skill_budget, max(0, system_budget - used - 120))
    skill_parts = _load_skill_prompts_budgeted(domains, counter, effective_skill_budget)
    used += sum(counter.count_text(s) for s in skill_parts) if counter is not None else 0
    catalog = _domain_catalog_line(loaded=domains, counter=counter)
    if counter is not None and used + counter.count_text(catalog) > system_budget:
        catalog = ""

    persona_prompt = ""
    if persona_mode:
        persona_prompt = _load_prompt(f"modes/{persona_mode}.md")
        if persona_prompt and counter is not None and used + counter.count_text(catalog) + counter.count_text(persona_prompt) > system_budget:
            budget_left = max(0, system_budget - used - counter.count_text(catalog) - 20)
            persona_prompt = _truncate_by_tokens(persona_prompt, budget_left, counter)

    parts = [p for p in (p0, hints) if p]
    parts.extend(skill_parts)
    if catalog:
        parts.append(catalog)
    if persona_prompt:
        parts.append(f"## 角色模式：{persona_mode}\n{persona_prompt}")
    return "\n\n---\n\n".join(parts)


def build_dynamic_system_prompt(domains: list[str] = None, persona_mode: str = None,
                                tier: str = None) -> str:
    """拼接动态系统提示词。

    默认使用分层瘦身版（P0 核心/安全/输出 + P1 任务要点 + P2 技能域预算 + 域目录），
    设置环境变量 CONTEXT_PROMPT_LAYER=legacy 可回退旧版全量提示词做 A/B。
    """
    layer = str(os.environ.get("CONTEXT_PROMPT_LAYER", "v2")).strip().lower() or "v2"
    if layer == "legacy":
        return _build_legacy_system_prompt(domains, persona_mode)
    return _build_slim_system_prompt(domains, persona_mode, tier)


def build_tools_param(loaded_domains: list[str] = None) -> list[dict] | None:
    """构建 API 工具参数列表"""
    return tool_data_provider.build_api_tools_param(loaded_domains)


def _load_prompt(filename: str) -> str:
    """读取提示词文件内容，带 mtime 缓存"""
    path = PROMPTS_DIR / filename
    if not path.exists():
        path = AGENT_SKILLS_DIR / filename
    
    if not path.exists():
        return ""
    
    mtime = path.stat().st_mtime
    # 缓存键包含完整路径，避免同名文件冲突
    cache_key = f"_file_{str(path)}_{mtime}"
    with _PROMPT_CACHE_LOCK:
        if cache_key in _PROMPT_CACHE:
            return _PROMPT_CACHE[cache_key]
    
    text = path.read_text(encoding="utf-8").strip()
    with _PROMPT_CACHE_LOCK:
        _PROMPT_CACHE[cache_key] = text
    return text


# ── 应用启动时一次性注册所有工具，消除惰性注册的不确定性 ──
_initialize_all_tools = _ensure_tool_registration
_initialize_all_tools()