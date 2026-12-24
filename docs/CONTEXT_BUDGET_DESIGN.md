# smartDesktop 上下文预算重构设计方案

> 版本：v1 设计稿 · 2026-12-24
> 适用范围：`D:\smartDesktop`（main @ `6a44a48`）
> 目标：一套同时覆盖“简单问答/单工具”和“多文件、多步骤、长对话复杂任务”的上下文裁剪方案

---

## 0. 设计原则

1. **先量准，再压缩**：所有决策基于真实 token 计数，不靠拍脑袋阈值。
2. **预算 = 模型窗口 − 输出预留 − 安全边际 − 固定项**，按模型动态计算，不写死 28000。
3. **静态部分越稳越好**：放最前面保证 provider 前缀缓存命中；动态内容（任务状态、摘要）放后面。
4. **可重建的丢，不可重建的留**：工具原始输出进 artifact 仓库，上下文只留“信封（摘要+引用）”；用户约束、关键数字、路径、决策绝不丢。
5. **绝不静默截断**：任何截断都必须带 `truncated: true` + `artifact_id/next_cursor`，模型知道信息少了，能主动取回。
6. **简单任务轻装，复杂任务重装**：分档（tier）决定系统提示规模、工具数量、历史保留量、输出预留和轮次上限；运行中可升档不可降档。
7. **压缩必须可验证**：压缩后重新计量，确认真的降到目标以下，且消息结构合法（`assistant(tool_calls)` 与 `tool` 一一配对）。

---

## 1. 现状诊断（实测，估算器口径）

| 组件 | 当前估算 tokens | 说明 |
|---|---|---|
| core.md + safety.md + output.md + 工具清单 | 17,010 | System Prompt，占 28k 的 61% |
| Tools Schema（单独传，未计入估算） | 2,300（默认 10 工具） | `estimate_messages_tokens` 只算 message.content，漏算 |
| 输出预留 max_tokens | 4,096 | |
| 阈值 | 28,000 − 4,000 = 24,000 | |

关键数字：

| 场景 | System | Tools Schema | 阈值内剩余（账面） | 扣掉 tools schema |
|---|---|---|---|---|
| 默认 10 工具 | 17,010 | 2,300 | 6,986 | 4,686 |
| 加载 `excel_analyze`（21 工具） | 19,759 | 4,567 | 4,237 | **−330** |
| 加载 `excel_analyze + office_word`（27 工具） | 21,321 | 5,695 | 2,675 | **−3,020** |

其他问题（详见 QA 分析）：
- 估算器 CJK 1.5 token/字可能高估中文 ~2 倍、低估 JSON/代码；
- L1 压缩 `_thinking_summaries`、L2 压缩 `_tool_call_history`，两者都不在 `conversation_messages` 中，压缩后计量不变，基本空转；
- L3 同步 fallback 在内容 >8000 字符时直接替换为“已省略 N 轮”，等于失忆；
- 截断口径分散：工具结果 8000 字符、excel_read 50 行、read_file 4000 字符、用户输入 12000 字符，且多处不告知模型；
- `memory_policy.yaml`（soft 6000 / hard 10000 / target 15000 / recent_turns 3）与循环内阈值双轨且自相矛盾；
- 本地 Ollama 模型实际 `num_ctx` 常小于 28k，固定预算会静默超窗。

---

## 2. 总体架构

新增 `core/context/` 包（或单文件 `core/context_manager.py`），包含四个组件：

```
core/context/
├── token_counter.py     # 计量：按模型计数，含 tools schema / tool_calls.arguments，带缓存与 usage 校准
├── budget.py            # 预算：按模型窗口与 tier 计算固定项/可用额度/水位线
├── artifacts.py         # ArtifactStore：大结果落盘，返回 artifact_id；read_artifact 工具分页取回
├── task_state.py        # TaskState：结构化任务状态（目标/约束/关键事实/待办/决策/产物）
└── manager.py           # ContextBudgetManager：prepare() 编排裁剪流水线；on_tool_result() 生成信封
```

现有模块的接入点：

| 位置 | 改动 |
|---|---|
| `core/react_engine.py` | 常量改为从 `config/context_policy.yaml` 读取；tier 状态、tool_calls 计数 |
| `llm_client.call_llm_and_parse`（1867-1927 行） | 删除现有 L1/L2/L3 块，改为 `context_manager.prepare(...)`，并记录账本 |
| `tool_data_provider` 工具结果处（`_truncate_result` 等） | 改为调用 `context_manager.on_tool_result(...)` 生成信封，原始结果入 artifact |
| `tools/file_tools.py excel_read` | 改为“摘要 + 预览 + total_rows + next_cursor”，不再硬截 50 行 |
| `tools/__init__.py build_dynamic_system_prompt` | P0/P1/P2 分层；工具清单文本去重；技能域按需注入且有 token 上限 |
| `core/agent_state.py` | TaskState 写入检查点；恢复时一并恢复；注入 `[TASK_STATE]` system 消息 |
| `memory/compressor.py` | 旧的 compress_messages 退化为“结构化摘要器”；统一 memory_policy 口径 |
| `core/tool_data_provider.py`、`config/settings.py` | 注册 `read_artifact` 工具；模型窗口配置表 |
| `config/context_policy.yaml`（新） | 所有阈值、水位、tier 参数集中配置 |

---

## 3. 统一计量（TokenCounter）

```python
class TokenCounter:
    def count_text(self, text: str) -> int: ...
    def count_item(self, item: ContextItem) -> int: ...
    def count_request(self, system_items, tools_schema, history, user_msg, output_reserve) -> TokenReport: ...
```

要求：
1. **计入全部输入**：
   - 每条 message 的 `content` + 角色开销（+4）
   - `assistant.tool_calls[].function.arguments`（当前漏算项）
   - `tools` schema JSON 整体（当前漏算项）
   - 多模态附件（图片按模型规则计，至少计占位开销）
2. **按模型选分词器**：
   - OpenAI/DeepSeek 兼容：优先 `tiktoken`（如 cl100k/o200k，DeepSeek 若提供 tokenizer 则用其）；
   - 无 tokenizer（Ollama）：用已校准的启发式（中文 ~0.7 token/字、ASCII ~0.3 token/字、JSON 标点按字符计），并用响应中的 `prompt_eval_count` 校准；
3. **真实用量回灌**：每次响应记录 `usage.prompt_tokens`，与估算比较，维护 `calibration_factor = actual / estimated`（EMA），偏差 >15% 时告警并更新系数。
4. **性能**：按消息内容哈希缓存 token 数；只对新增/修改的消息重新计算。
5. 每次请求输出一行账本日志：
   `{"model":..., "window":..., "system":..., "tools":..., "history":..., "input":..., "output_reserve":..., "used_pct":...}`

---

## 4. 预算模型（Budget）

### 4.1 公式

```
W        = 模型上下文窗口（tokens，来自模型配置/探测）
R_out    = 输出预留（按 tier）：SIMPLE 1024 / STANDARD 4096 / COMPLEX 8192（不超过模型 max_output）
S        = 安全边际 = 5% * W
C_fixed  = tokens(system_prompt) + tokens(tools_schema)
D        = max(0, W - R_out - S - C_fixed)      # 可自由支配的“流动预算”
```

发送前硬校验：`estimated_prompt_tokens + R_out <= W * 0.95`，否则继续裁剪；仍不行则返回明确错误（让用户缩小任务范围），**不允许把超窗请求发出去**。

### 4.2 模型窗口配置示例

```yaml
context:
  model_windows:
    deepseek-chat:      {window: 65536,  max_output: 8192}
    deepseek-reasoner:  {window: 65536,  max_output: 8192}
    qwen-plus:          {window: 131072, max_output: 8192}
    gpt-4o:             {window: 128000, max_output: 16384}
    ollama:             {window: null,   max_output: 4096}   # null=运行时读 num_ctx，读不到按 4096 兜底并提示
  default_window: 32768
```

> 实际数值需按厂商当前文档/实测 `prompt_eval_count` 校准；关键是**不再用常量 28000**。

### 4.3 水位线（基于当前占用 / W）

| 水位 | 动作 |
|---|---|
| 0–60% | 正常，不做任何裁剪 |
| 60–80%（soft） | 开始“老化”：把旧轮次的工具原始结果替换为 gist（保留 artifact 引用） |
| 80–92%（hard） | 把最旧的已完成轮次组做结构化摘要，替换为摘要消息 |
| >92%（emergency） | 继续丢弃已摘要的旧组 / 卸载未使用的域技能；仍超则拒绝发送并请用户缩小范围 |

---

## 5. 简单 / 复杂任务分档（Tier）

### 5.1 分档表

| 维度 | T0 规则直答 | T1 SIMPLE | T2 STANDARD | T3 COMPLEX |
|---|---|---|---|---|
| 触发条件 | 意图路由 L0/L1（问候、时间、日期、星期） | 单轮问答 / 单工具 / 预计 ≤3 步 | 默认：需要工具但未达复杂信号 | intent L3、计划模式、多文件、多产物、预计 >8 步 |
| LLM 调用 | 否（本地直答） | 是 | 是 | 是 |
| System 预算上限 | 0 | ≤2,000 tokens | ≤5,000 tokens | ≤8,000 tokens（含已加载技能） |
| 工具注入 | 无 | 仅 `always_inject`（10 个）；域按需加载 | always_inject + 已加载域 | 同左 + 计划/校验类 |
| 输出预留 R_out | — | 1,024 | 4,096 | 8,192（或模型上限） |
| 历史原文保留 | — | 最近 1–2 轮组 | 最近 3 轮组 | 最近 4–5 轮组 |
| 旧工具结果 | — | 直接 gist，不做 LLM 摘要 | gist + artifact 引用 | gist + artifact + 摘要 |
| 已加载技能提示词 | 不加载 | ≤1 个域，≤800 tokens | 所有已加载域，合计 ≤1,500 | 合计 ≤2,500，超限按使用频率保留 |
| TaskState | 不需要 | 极简（目标+关键参数） | 需要 | 完整（含计划、决策、待办、产物） |
| 最大轮次 | — | 6（触发升级） | 15 | 30 |
| 检查点 | — | 不需要 | 可选 | 每步保存 |

### 5.2 分档判定与自动升级

```python
def choose_tier(user_msg, intent, model_cfg):
    if intent.route_level in ("L0", "L1"):
        return "T0_RULE"
    if intent.route_level == "L3" or looks_multi_step(user_msg) or count_files(user_msg) >= 2:
        return "T3_COMPLEX"
    if intent.route_level == "L2" and not looks_needs_tools(user_msg):
        return "T1_SIMPLE"
    return "T2_STANDARD"

# 运行中（只看不降）：
if tier == "T1_SIMPLE" and tool_calls_so_far > 3:
    tier = "T2_STANDARD"
if tier == "T2_STANDARD" and (tool_calls_so_far > 8 or planner_active or loaded_domains >= 2):
    tier = "T3_COMPLEX"
if model_cfg.window < 8192:
    tier = min(tier, "T1_SIMPLE")   # 小窗口模型只能跑轻任务
```

- `looks_multi_step` 可复用现有意图路由 L3 关键词（动作+产物）并补充“对比/汇总/报告/PPT/多表”；
- 初始分档偏保守（宁可先 STANDARD，必要时升 COMPLEX）；运行中只升不降，避免上下文被反复裁剪；
- 简单任务轻装的核心收益：T1 不加载领域技能、不建摘要、不建计划，只发精简系统提示 + 10 个基础工具，一次问答成本最低。

### 5.3 示例：同样的 W=28000 保守窗口下

| 场景 | 旧方案 | 新方案估算 |
|---|---|---|
| 默认（T2，system≤5k，tools 2.3k，R_out 4096，S=1400） | 流动预算 4,686 | D = 28000−5000−2300−4096−1400 ≈ **15,204** |
| 加载 Excel 域（T2，system≈6k，tools 4.57k，R_out 4096，S=1400） | **−330（已超）** | D = 28000−6000−4567−4096−1400 ≈ **11,937** |
| 复杂任务（T3，W=64000，system≤8k，tools≈5.7k，R_out 8192，S=3200） | 固定 28k 不够 | D = 64000−8000−5695−8192−3200 ≈ **38,913** |
| 复杂任务被迫在 W=28000 跑（T3 降配：R_out=4096） | — | D = 28000−8000−5695−4096−1400 ≈ **8,809**，仍可跑中等复杂度 |

> 以上为新方案“流动预算”估算；system 瘦身到 5k/8k 是实现前提（见 §6）。

### 5.4 流动预算 D 的内部分配（T2/T3）

| 分区 | 占比 | 说明 |
|---|---|---|
| 任务状态 TaskState | 固定上限 600–1,000 tokens | 永远置顶保留，不参与裁剪 |
| 最近轮次原文（含 tool_calls 对） | ≈35% | T3 可到 40% |
| 旧工具结果 gist | ≈20% | 每条 gist 建议 ≤60 tokens；原始数据在 artifact |
| 历史摘要 | ≈10% | 结构化摘要，只存事实/决策/未决项 |
| 本轮新增与在途（当前用户输入 + 本轮工具返回） | ≈20% | 允许临时占用 headroom |
| 预留余量 | ≈15% | 给下一轮模型输出/长输入缓冲 |

---

## 6. 静态提示词分层与瘦身（实现前提）

当前 core/safety/output + 工具清单共 17,010 tokens。目标是：

| 层 | 内容 | 预算 |
|---|---|---|
| **P0 静态核心**（永远） | 身份、安全红线（精简版）、工具调用契约、输出格式最小集 | T1 ≤1,200；T2/T3 ≤2,000 |
| **P1 任务类型附加** | 按任务类型启用（数据分析/文档生成/系统操作）简短指引 | ≤800 |
| **P2 领域技能** | 来自 `prompts/skills/*.md`，仅已加载域，合计超限时按最近使用保留 | T1 ≤800；T2 ≤1,500；T3 ≤2,500 |
| **工具清单文本** | **删除重复**：tools schema 已有描述，system 里只保留“未加载域名列表”一行；不重复列工具 | ≤150 |

关键点：
- core/safety/output 的详细示例、长表格移到 on-demand 文件，只在对应任务类型加载；
- 三个静态文件同时提供 `prompts/legacy/` 备份，便于 A/B 与回滚；
- 静态前缀顺序固定（P0 → P1 → P2 → 动态任务状态 → 历史），保证前缀缓存命中；动态的 TASK_STATE 放在靠后位置，不破坏缓存前缀。

---

## 7. 工具结果信封（收益最大的一环）

### 7.1 信封结构

工具执行完成后，`ContextBudgetManager.on_tool_result(tool_name, args, raw_result)` 负责：

1. 若原始结果超过 `per_result_cap`（T1 600 / T2 1200 / T3 2000 tokens 或按字符近似）：
   - 原始结果完整写入 `ArtifactStore`：`DATA_DIR/data/artifacts/<session>/<artifact_id>.json`（记录 tool、args、timestamp、sha256）；
   - 生成给模型看的信封：

```json
{
  "ok": true,
  "summary": "销售明细_2026Q3.xlsx：1200 行 × 10 列；表头在第 3 行；按部门汇总见下",
  "key_facts": {"total_rows": 1200, "departments": 4, "销售额合计": 10144535.19},
  "preview": "订单号 | 部门 | 销售额\nSO... | 销售二部 | 765.16",
  "artifact_id": "art_7f3c2a",
  "truncated": true,
  "next_cursor": "offset=50&limit=50",
  "hint": "需要更多行请调用 read_artifact(artifact_id='art_7f3c2a', offset=50, limit=50) 或 excel_aggregate 让本地先聚合"
}
```

2. 结果 <= 上限：原样返回（不产生 artifact）。

### 7.2 新工具（注册到 TOOL_REGISTRY，仅 always_inject 的轻量定义）

```python
@register_tool
def read_artifact(artifact_id: str, offset: int = 0, limit: int = 50) -> str:
    """分页读取被压缩的工具结果原文。返回同样受 per_result_cap 约束。"""
```

### 7.3 结果分类（决定是否可安全丢弃）

| 工具类型 | 示例 | 可重建性 | 老化策略 |
|---|---|---|---|
| 本地读取/查询 | `read_file`、`excel_read`、`search_files`、`scan_directory` | 高（文件还在） | 旧轮次直接变 gist + artifact_id |
| 本地计算 | `excel_pivot`、`excel_merge` | 中（结果文件可重读） | gist 保留关键数字 + artifact_id |
| 执行/系统操作 | `execute_command`、`write_file`、`modify_registry` | 低（副作用不可重放） | gist 保留退出码/产出路径/结果摘要，绝不丢成功标志 |
| 网络/外部 | `web_search`、`fetch_webpage` | 低（结果会变） | gist 保留标题/链接/关键句，必要时保留摘要全文（受预算） |
| GUI/截图 | `gui_screenshot` | 图片 | 仅保留 artifact 引用 + 尺寸/文件名 |

### 7.4 excel_read 改造（配套）

```python
excel_read(file_path, sheet_name=None, header_row=None, max_rows=100, offset=0)
# 返回：
{
  "success": true, "columns": [...], "header_row": 2, "total_rows": 1203,
  "summary": {"numeric_columns": {"销售额": {"sum":..., "mean":...}}, "empty_columns": [...]},
  "data": [... 最多 max_rows 行，且经信封压缩 ...],
  "next_cursor": "offset=100" 或 null,
  "truncated": true/false
}
```

推荐让模型优先用聚合工具（`excel_pivot`/未来的 `excel_aggregate`）直接拿结论，减少把明细搬进上下文。

---

## 8. TaskState：复杂任务不“失忆”的核心

```python
@dataclass
class TaskState:
    goal: str                       # 用户原始任务（不可改）
    constraints: list[str]          # “只要华东区”“金额单位万元”“不要改源文件”等
    user_prefs: dict                # 格式/称呼/风格偏好
    key_facts: dict                 # 指标值、口径、来源（代码/摘要更新）
    artifacts: dict                 # 路径/artifact_id -> 一句话描述
    decisions: list[str]            # 已确认的方案（脱敏）
    todo: list[str]                 # 未完成步骤（来自 Planner）
    done: list[str]                 # 已完成步骤（一句话）
    current_focus: str
```

- **写入规则**：任务开始时写入 goal；每次工具成功后由代码确定性提取（路径、文件、成功/失败、关键数值），LLM 只负责“非结构化要点”的可选更新；
- **注入方式**：作为一条 `role: system` 的动态消息 `[TASK_STATE]` 放在历史之前、静态提示之后；占用 ≤800 tokens；超限时优先压缩 `done`，绝不砍 `goal/constraints/key_facts`；
- **持久化**：随检查点写入（`TaskCheckpoint` 增加 `task_state_json` 字段），恢复时原样还原；
- **作用**：即使旧轮次全被摘要/丢弃，模型每轮仍能看到“目标、约束、关键数字、已完成/未完成”，复杂任务不再因压缩跑偏。

---

## 9. 裁剪流水线（ContextBudgetManager.prepare）

每轮调用 LLM 前执行：

```
输入：conversation_messages, tools_param, model, tier, task_state

0. normalize：过滤空白消息、压缩重复换行/ANSI 控制符、超长 base64/二进制转 artifact 引用
1. count：TokenCounter 计算 total = system + tools_schema + history + input + R_out
   若 total <= W*0.95 → 直接返回（不做任何压缩，保证简单任务零开销）
2. soft（>60%）：老化（aging）
   - 对“非最近 N 轮组”的工具结果逐条替换为 gist（若尚无 artifact，则先入 artifact）
   - 旧轮次的 reasoning_trace/思考摘要直接丢弃（它们不在 API 必需 messages 中，注意保留现有 _thinking_summaries 的外部用途）
   - 重算
3. hard（>80%）：摘要
   - 按“轮次组”从最旧开始选连续组（组 = assistant(tool_calls) + 全部配对 tool 消息，或一轮 user+assistant 文本），保证不切成孤儿 tool；
   - 调摘要器（便宜模型或同模型短 prompt，超时 8s）生成结构化摘要：
     {"已完成": [...], "关键事实": {...}, "未决": [...], "产物": {...}}
   - 与 TaskState 合并；用一条 [SUMMARY] system 消息替换这些组；
   - 重算
4. emergency（>92%）：
   - 卸载未使用的域技能（对应 tool schema 从 tools_param 移除，需同步 loaded_domains）；
   - 继续摘要/丢弃更旧的已摘要组；
   - 仍超 → 返回 BudgetExceeded（带当前账本），由上层给用户明确提示，不发送超窗请求
5. verify：
   - total <= W*0.95；
   - 每个 assistant(tool_calls) 的每个 id 都有紧随的 tool 消息；
   - 无 orphan tool；无 pinned 项丢失；返回 (messages, TokenReport, CompactionReport)
```

### 9.1 不可裁剪（pinned）清单

- 静态 system 消息（P0/P1/P2）；
- TaskState 消息；
- 当前用户消息（原始任务）；
- 最近 N 个轮次组（原文）；
- 当前正在进行的 tool_call 及其全部 tool 返回（哪怕它很长，也先走信封压缩而不是删除）；
- 等待确认的 confirmation 状态/令牌消息；
- 未完成的 plan 步骤（约束在 TaskState 中）。

### 9.2 摘要器要求

- 输入：即将被压缩的旧轮次组（去掉工具结果全文，改用 gist）+ 旧 TaskState；
- 输出：严格 JSON 结构化摘要（字段见 §8）；
- 规则：不得编造数字；数字/路径/文件名/单位必须逐字保留；
- 摘要消息本身预算：≤400 tokens（T2）/≤600（T3）；
- 超时/模型不可用 → **确定性 gist 降级**（“已完成：读取 A、透视 B；关键数字：…；文件：…”），而不是当前的“已省略 N 轮”。

---

## 10. 配置样例（config/context_policy.yaml）

```yaml
context:
  default_window: 32768
  safety_ratio: 0.05
  hard_limit_ratio: 0.95
  watermarks: {soft: 0.60, hard: 0.80, emergency: 0.92}
  model_windows:
    deepseek-chat: {window: 65536, max_output: 8192}
    ollama: {window: null, max_output: 4096}
  tiers:
    T1_SIMPLE:
      system_budget: 2000
      output_reserve: 1024
      history_groups: 2
      per_result_tokens: 600
      max_turns: 6
      skill_budget: 800
      enable_summary: false
    T2_STANDARD:
      system_budget: 5000
      output_reserve: 4096
      history_groups: 3
      per_result_tokens: 1200
      max_turns: 15
      skill_budget: 1500
      enable_summary: true
    T3_COMPLEX:
      system_budget: 8000
      output_reserve: 8192
      history_groups: 5
      per_result_tokens: 2000
      max_turns: 30
      skill_budget: 2500
      enable_summary: true
      use_planner: true
  artifacts:
    dir: data/artifacts
    max_age_days: 30
    max_total_mb: 500
  allocation:
    task_state_tokens: 1000
    recent_ratio: 0.35
    gist_ratio: 0.20
    summary_ratio: 0.10
    in_flight_ratio: 0.20
    headroom_ratio: 0.15
```

---

## 11. 实施路线（约 2 周，1 人）

| 阶段 | 内容 | 产出 | 工时 |
|---|---|---|---|
| 0 | 埋点：TokenCounter 只统计不改行为 + 每请求账本日志 + 与 API usage 对比 | 基线报告（system/tools/history/input/output 占比） | 1 天 |
| 1 | `core/context/` 基础：types、TokenCounter（含 tools/arguments 计数）、Budget 公式、tier 配置 | 单元测试 | 2 天 |
| 2 | 工具结果信封 + ArtifactStore + `read_artifact` 工具 + excel_read 游标化 | 改造 `tool_data_provider`/`file_tools`，回归测试 | 2–3 天 |
| 3 | 系统提示分层瘦身（P0/P1/P2，删工具清单重复，safety 精简版） | 新 prompts + 旧版备份，A/B 评测 | 2–3 天 |
| 4 | 替换 L1/L2/L3 为 prepare 流水线；摘要器；TaskState + 检查点集成 | 删除旧压缩块，配对不变量测试 | 2–3 天 |
| 5 | 模型窗口配置（含 Ollama num_ctx 检测）、合并 memory_policy 口径 | 配置统一 | 1 天 |
| 6 | 评测：多表/长文/15 步任务 × N 次；指标对比 | 报告写进 README | 2 天 |

---

## 12. 验收指标

| 指标 | 目标 |
|---|---|
| 计量偏差（估算 vs `usage.prompt_tokens`） | ≤ ±15% |
| System prompt tokens | T1 ≤2,000 / T2 ≤5,000 / T3 ≤8,000 |
| 加载任意域后 `system+tools+R_out+S` | ≤ W×0.90（W=28000 时 Excel 域约 16.1k，达标） |
| 任何工具结果 | 超限必带 `truncated` + `artifact_id/next_cursor`，无静默截断 |
| 压缩消息结构 | 100% 无 orphan tool；`assistant(tool_calls)` 与 tool 配对完整（属性测试/随机压力） |
| 关键信息保留 | 基准用例中数字/路径/用户约束保留率 ≥95%（golden set） |
| 简单任务开销 | T1 单问单工具比旧版输入 tokens 降 ≥40% |
| 复杂任务 | “3 张表 → 对比分析 → Word + PPT”（≥15 工具调用）可完成，不被上下文卡死 |
| 成本 | 同评测集单任务 token 成本降 ≥30% |
| 稳定性 | 100 次回归无 context_length_exceeded / 配对 400 错误 |

---

## 13. 风险与回滚

- **提示词瘦身改变模型行为**：保留 legacy prompts + 开关 `CONTEXT_PROMPT_LAYER=legacy|v2`，用 e2e 集对比通过率后再切换默认；
- **摘要质量不可控**：结构化字段 + 确定性路径/数字提取兜底；摘要失败走 gist 降级，不允许“省略”；
- **API 兼容性**：压缩只改消息列表，不改 `tool_calls` 结构；保留 `tool_call_id`；DeepSeek reasoning 字段若存在需一并保留/按规则丢弃；
- **旧检查点/旧会话**：normalize 层兼容旧 messages（无 metadata 视为原文）；
- **性能**：token 计数按 hash 缓存；摘要调用走便宜模型/短 prompt 并有超时。

---

## 14. 一句话总结

简单任务走 T1“轻系统提示 + 基础工具 + 无摘要”，复杂任务走 T3“结构化 TaskState + 工具结果信封 + 老轮次摘要 + 动态预算”，所有请求用真实 token 计量在发送前硬校验；大结果永不进上下文而是进 artifact 仓库按需取回。这样同一套机制既能把简单问答成本压到最低，又能让复杂任务在压缩后保持“不失忆、不超窗、可追溯”。
