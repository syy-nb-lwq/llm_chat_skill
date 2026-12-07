# DeepSeek Harness 技术架构与本项目对比：设计改进建议

> 日期：2026-12-04
> 状态：比对报告 / 待评审。**本文不修改代码**。按项目约定，任何子系统改造在评审通过后另出「详细设计」再实施。
> 比对口径：DeepSeek Harness 以其官方仓库 `deepseek-ai/deepseek-harness` 的架构与子系统文档为准；本项目以当前工作树源码为准，文档只作旁证（存在漂移，见 §8.3）。

---

## 1. 一句话结论

DeepSeek Harness 的核心不是"更多工具"，而是三条机制：**一切皆插件的可替换 seam**、**以仅追加事件日志为唯一事实来源**、**把策略与执行解耦的统一工具管线**。

本项目在**意图分层、技能版本化、自演化闭环、中文记忆召回**上做得更细、更贴近自身场景；但在**运行时可替换性、事件溯源、原生工具协议、用户级取消、token 计量与收敛接线、权限与沙箱的强制边界**上存在结构性差距。其中有几项不是"没做好"，而是**设计宣称与代码接线不一致**（断言收敛、token 预算、`convergence_policy`），应优先修。

优先级建议：

- **P0（先修，低风险高收益）**：原生 function calling + 工具集快照；用户级取消；断言收敛接入主链；token 计量接线；默认安全边界。
- **P1（架构级，先出详细设计）**：仅追加事件日志作为唯一事实来源；compaction seam；工具执行管线与审批/守卫；LLM/工具/Prompt 三个 seam。
- **P2（长期）**：异构子 Agent provider（ACP / dsh-sdk）；目标跨轮持久化；PTC 受控代码模式；知识库 ingestion；测试证据与文档同步。

---

## 2. 两者定位不同：先说清楚"不能照搬什么"

| 维度 | DeepSeek Harness | 本项目 |
|---|---|---|
| 产品形态 | 通用 Agent 运行时 / 基准测试环境（`Model + Harness = Agent`） | 本地单用户中文助手 + 自演化技能系统 |
| 主要语言 | TypeScript / Node.js（Cordis 插件树） | Python（FastAPI + asyncio） |
| 用户模型 | 可接 Web / SDK / ACP / Desktop，多会话、可委派 | 明确本地单用户，`infra/auth.py:1-13` 写明无登录无令牌 |
| 知识形态 | 技能、文档、插件生态 | `skills/` YAML 版本化技能 + `core/semantic_memory.py` 画像/经验 |
| 发布状态 | 官方标注 developer preview，未经安全审计 | 内部项目，未声明对外服务 |

因此**不建议**把本项目重写成插件框架，也不建议为了对标而引入 Node 依赖。应该迁移的是"机制"：事件溯源、seam 边界、统一管线、可重建性、强制策略。

---

## 3. 架构对照总表

| 维度 | DeepSeek Harness | 本项目（源码事实） | 判断 |
|---|---|---|---|
| 扩展模型 | 一切皆插件；Cordis 只做加载/依赖/副作用回收；seam = Service Definition + Provider + Consumer | `ToolHub` + `MCPSource` + 目录扫描 + 配置开关；核心循环/上下文/记忆写死在 `core/` | **明显差距**：本项目扩展点集中在工具层，循环本身不可替换 |
| 配置组装 | profile → bundle → patch → `--patch` overlay，可 `--dump-config` 看最终树 | `infra/config.py`（pydantic-settings）+ `.env`，67 个键；开关散落 | 中等差距：可配但不可组合、不可热替换 |
| 事实来源 | `Session` 仅追加 `SessionEvent`，`deriveMessages()` 从日志派生；回放 = 重新派生 | 上下文在 `core/context.py` 内存、`sessions.db` 全量消息、`core/trace.py` 分阶段、`memory/audit/` 审计，多份状态 | **明显差距**：同一轮事实分散，回放/分叉不可靠 |
| 循环模型 | Turn（用户输入）→ 多个 Step（一次模型请求 + 其工具调用）→ tool/result 驱动下一步 | `Agent.handle` → `ManagerAgent.plan` → `run_goal_loop` → `_synthesize`，计划文本驱动 | 结构不同：本项目是"规划器 + 目标循环"，不是模型原生多步工具循环 |
| 工具协议 | 模型原生 tool call，`ToolStep` 在请求前冻结本步可用工具；schema 只暴露 name/description/parameters | 让模型输出 JSON 计划文本，正则抠 JSON（`core/agent_base.py`），`_passes_schema` 只查 required + 顶层 enum | **明显差距**：无 tool_call_id 因果链、无原生并行块 |
| 工具执行 | `tool/call` 先落日志 → `tools/pre-execute` → 单调 guard → 审批 → `tools/execute` around → 工具体 → FS gate → `tools/post-execute` → `tools/result` | `ToolHub.call_tool` → `validate_params` → `Tool.execute`；重试/超时在 `agents/learning.py`；健康度记账在 hub | **明显差距**：策略不在唯一管线里，工具各自承担治理 |
| 审批 / 权限 | `ask` / `never`，`allowed-once` 是唯一授权；无应答即 `unavailable` 并拒绝；权限预设捆绑沙箱模式 | `require_auth` 是 no-op；工具可见性靠裁剪 + `visibility/owner` 校验；无用户审批 | **明显差距**，且默认 `code_exec_enabled=True`，不可直接对外 |
| 沙箱 | 每次调用解析策略；`read-only` / `workspace-write` / `danger-full-access`；Linux bwrap/Landlock、macOS Seatbelt、Windows ACL；fail-closed，无静默透传 | 独立子进程 + `-I` + env 白名单 + AST 黑名单；源码自述"崩溃隔离，不是安全边界"；写路径统一 `guard_write()` | 本项目路径守卫做得好；进程隔离等级低一档 |
| 上下文压缩 | `ctx.compaction` seam；pressure / context-overflow 触发；先剪枝工具结果再摘要；`replace` 遮蔽旧节点而非删除；compaction 锁；请求序列/KV cache 连续 | `Context.to_llm_messages` 按字符预算裁剪；`session_rollup.maybe_rollup` 摘要原文不删 | 本项目有等价思路，但无 token 计量、无遮蔽投影、无锁与崩溃恢复 |
| 提示词组装 | 有序 section/context/tool/variable provider + waterfall；`systemUpdates()` 区分追加与重建；压缩后重建；retirement 通知 | `agents/prompts.py` 集中模板；稳定前缀进 system，易变块挂 user 末尾保护前缀缓存 | **本项目有优势意识**：但缺可注册 section 与重建协议 |
| 取消 / 中断 | `Agent.cancel(cause)`、`whenIdle()`、`runMaintenance()`、`inbox` 的 `nextTurn`/`nextStep`、`steer()`、`inject()`；请求各阶段可取消且不提交半截状态 | 无用户可见停止事件；`EV_TASK_CANCEL` 属 AUDIT 且用于子 Agent；`Session.close()` 才 cancel worker | **明显差距** |
| 错误恢复 | `assistant/attempt` 记录失败/重试/取消；`agent/request-error` waterfall 决定重试；重试不重复 pre-step 与用户消息 | 流式→非流式回退、JSON 截断抢救、规划失败兜底、`downgrade()`；失败轮工作记忆 dump | 本项目恢复手段多但不统一、不可回放 |
| 多 Agent | subagent provider seam；本地可续子 Agent + 外部 ACP / dsh-sdk；树、名称、消息、steer、中断权限、outputSchema、容量/深度上限 | `core/subagents.py`（1511 行）+ `core/agentkit/`，能力矩阵、委派树、黑板、预算树 | 本项目能力丰富，但后端绑定、协议不开放 |
| 目标 / 收敛 | `goal/change` 事件 + CAS revision + phase(active/paused/blocked/complete) + maxGoalRounds；持久化状态与进程内 activation 分离 | `run_goal_loop` 内存目标 + `goal_done` 自报；`core/convergence.py` 只在子 Agent 侧接线 | **明确缺陷**：主链没有接断言收敛 |
| 可观测性 | Trajectory = 仅追加日志；恢复、分叉、检索、回放共用同一事件流；token meter 贯穿 | `trace` + `audit` + `turns` + `sessions.db` 四套；`/api/traces` 等端点 | 数据都有，但**不能重建"模型当时看到了什么"** |
| 测试与门禁 | 快照测试、vitest、doc-sync 校验（catalog / 翻译配对）、`BENCHMARK.md` | 101 个测试文件、意图/画像基线、异常棘轮；但测试状态证据互相矛盾 | 见 §8.3 |

---

## 4. 关键差异逐项展开

### 4.1 扩展机制：硬编码组合 vs seam

Harness 的 seam 是一个三元组：**Service Definition（接口）+ Service Provider（实现）+ Consumer（通常是面向模型的工具）**。换掉 Provider 就换掉整个产品的一块能力：文件系统与进程共享同一个执行世界，把两者指向远程沙箱，Bash / PTY / LSP 一起搬过去，无需专用分支（`docs/architecture.zh.md`、`docs/capability-seams.zh.md`）。

本项目对应位置是：

- `ToolHub.register_source()` / `MCPSource` —— 只有工具层是真正可扩展的；
- `infra/providers/` —— 模型层有 registry，但只换 provider，不换消息组装与循环；
- `core/agent.py`、`core/goal_runner.py`、`core/context.py` —— 循环、目标、上下文都是具体实现，插件无法介入。

**改进点**：不必全面插件化。先选三个 seam 做最小可替换接口：`LLMProvider`、`ToolExecutor`、`PromptAssembler`。判据是"换一个实现能跑通现有测试"，而不是"支持热插拔 UI"。

### 4.2 唯一事实来源：事件溯源 vs 多份状态

Harness 的不变量非常硬（`docs/subsystems/session.zh.md`）：

- `Session` 是仅追加日志，`seq = log.length`，已提交事件不可变；
- LLM 消息历史**从不单独存储**，由 `deriveMessages()` 从 surface 派生；
- 每个模型 attempt 必须有 settlement：要么 `assistant/message`，要么 `assistant/attempt`；失败 attempt 可保留 usage，但不得虚构 assistant message；
- 压缩用 `surfaceOp: replace` 遮蔽旧节点，**日志不删**；
- 未知且 required 的事件必须拒绝重构，不能静默忽略。

本项目的现状是：`core/context.py` 管内存消息、`core/session_memory.py` 全量写 `sessions.db`、`core/trace.py` 记耗时、`memory/audit/` 记审计事件。每一份都能回答一部分问题，但**没有一份能回答"这个 Step 模型实际看到了什么"**。这会直接影响回放、分叉、失败复盘和成本归因。

**改进点**：先做"只增不改"的 TurnEvent 流，覆盖 `turn/start`、`step/start`、`request/header`、`assistant/message|attempt`、`tool/call`、`tool/result`、`step/end`、`turn/end`、`compaction/*`。保留现有 DB 作为投影，不一次性推翻。

### 4.3 Agent Loop：Turn/Step 显式模型 + 取消

Harness 把一个 Turn 拆成可观察的 Step：一次模型请求 + 它提出的工具调用；工具结果写日志后触发下一步。关键机制（`docs/architecture.zh.md`、`docs/agent-lifecycle.zh.md`）：

- `agent/pre-step` waterfall 可接纳/改写/拒绝已领取消息；拒绝则 Turn 不消耗 Step；
- `prepareCall()` 绑定适配器；任一阶段取消都不提交系统候选与用户消息；
- `agent/request-error` waterfall 决定同 Step 内重试，重试不重复 pre-step 与用户消息；
- `Agent.cancel(cause)` 首因胜出；`steer()` 在下一步边界生效，`inject()` 不唤醒循环；
- `whenIdle()` 覆盖整个 Agent 的静默期，`runMaintenance()` 在真正 idle 时跑后台任务。

本项目对应位置：`core/agent.py::Agent.handle` → `core/agent_turn.py::_plan_turn` → `core/goal_runner.py::run_goal_loop` → `_synthesize`。循环本身有预算、打转检测、重试和兜底，工程细节不弱；缺的是**用户可见的抢占点和消息投递语义**。

**改进点**：补 `cancel(reason)` + `stop` 事件 + 各 await 点的 `CancelledError` 收敛；把用户中途补充的话做成 `steer`（下一步生效）而不是简单追加到队列尾。

### 4.4 工具协议：原生 tool call vs JSON 计划文本

这是最影响效果与成本的差异。

Harness：

- 模型提出结构化 tool call，`ToolStep` 在请求前冻结本步工具集；请求期间工具被替换/新增，直接用 `UNKNOWN_TOOL` 失败，不事后猜；
- `projectToolSchema()` 只暴露 `name` / `description` / `parameters`，执行函数、超时、钩子、UI 元数据一概不泄漏；
- 参数在 pre-execute 阶段**不可改写**，保证历史、审计、UI、执行一致；
- `isConcurrencySafe(args)` 显式 opt-in，默认独占；exclusive 调用形成 barrier，批次按模型顺序返回。

本项目：

- `infra/providers/base.py` 等四处定义了 `supports_function_calling()`，全仓**没有任何 `tools=` / `tool_choice` 传参点**（已检索核实）；
- 规划器靠提示词约束模型输出 JSON（`agents/prompts.py`），解析用正则抠 JSON（`core/agent_base.py:244,274-287`）；
- 校验 `_passes_schema` 只查 required 与顶层 enum；`validate_params` 在 schema 缺失时直接放行（`tools/validation.py:266-268`）；
- 工具可见性靠 `_plan_allowed_tools` contextvar 裁剪 —— 思路对，但发生在使用之前而非协议层。

**改进点**：P0 接 OpenAI / Anthropic 原生 function calling，保留现有"文本计划"作为 fallback（本地模型可能不支持）。`ToolStep` 快照移植过来，可以复用现有 `allowed_tools` 机制。

### 4.5 工具执行管线：治理集中 vs 分散

Harness 的执行管线把通用治理从工具实现里抽出来（`docs/tool-execution-pipeline.zh.md`）：

```
tool/call（先落日志）
  → tools/pre-execute（hook / permission / sandbox）
  → monotonic guards（只能拒绝，不能反向允许）
  → approval（ask / never，无应答即拒绝）
  → tools/execute（around：timeout / retry / metrics）
  → 工具体 execute()
  → fs/write-intent / fs/edit-intent（文件副作用闸门）
  → tools/post-execute（accept / block / replace）
  → projectContent / finalizeContent
  → tools/result（冻结的权威结果）
  → Session 持久化
```

两个值得直接借鉴的不变量：

1. **策略单调收紧**：guard 没有 allow 结果，监听器顺序无法把拒绝改回允许；
2. **内容替换不是保密**：`post-execute` 改 content 只是展示策略，要隐藏程序化值必须 `block` 或替换 value。

本项目 `ToolHub.call_tool`（`tools/hub.py:243-302`）是唯一执行口，这是好基础；但重试/超时在 `agents/learning.py`，权限在 hub 和规划器两处，文件写守卫在 `core/workspace_paths.py`，结果摘要在 `core/goal_runner.py`。**收口点存在，治理逻辑没收口**。

**改进点**：把现有散落逻辑挂到 `ToolHub.call_tool` 的一条管线里，先做守卫与审批，不必立刻做 waterfall。

### 4.6 压缩与 token：机制齐全 vs 字段存在但未接线

Harness 的压缩是独立 seam：`agent/pre-step` 检测 pressure、`agent/request-error` 处理规范化上下文溢出；触发后先跑 `ctx.toolResultPruner` 剪枝，再决定是否摘要；用 `compaction/start` / `compaction/end` 做日志锁（中途崩溃留下可检测的遗留锁）；摘要通过 `surfaceOp: replace` 遮蔽旧节点；替换后按 generation 重建 system 并开启新请求序列以保护 KV cache。

本项目：

- `Context.to_llm_messages(max_tokens)` 按 `×2` 字符估算裁剪（`core/context.py:233-279`）；
- `session_rollup.maybe_rollup` 用 LLM 摘要，原文不删；
- `StepLedger` **有** `max_tokens` 字段（`core/step_ledger.py:80,89,201`），但 `run_goal_loop` 构造时只传 `max_steps / max_seconds / max_cycles_fuse`（`core/goal_runner.py:439-443`，已核实）；
- `LLMClient.count_tokens()`（`infra/llm.py:172-187`）未被预算链路使用。

**改进点**：先把已有的 `max_tokens` 接上 `record_llm()`，让预算成为真实约束；再考虑 replace 投影。顺序不能反。

### 4.7 收敛：设计宣称 vs 主链接线

这是本项目最需要正视的一条。

- `run_goal_loop` 有 `checks` 参数，非空时走 `_run_with_checks()`（`core/goal_runner.py:445-451`）；
- 但主链调用点 `core/agent_turn.py:98-108` **没有传 `checks`**（已核实）；
- `core/convergence.py::run_attempt()` 只在子智能体侧接线（`core/subagents.py`、`core/agentkit/runtime.py`）；
- `infra/config.py:217` 的 `convergence_policy: "v2" | "legacy"` 全仓只有定义、注释和 `docs/28`，**没有任何读取点**（已检索核实）。

结果：`docs/28` 宣称的"验收断言决定停不停"只是子 Agent 行为；主链仍然靠模型自报 `goal_done`。这与项目想要的"防夸大、防没做完"直接冲突，也是 `docs/31`、`docs/32` 中那类运行期缺陷的土壤。

**改进点**：P0 把主链 `checks` 接上，并让 `convergence_policy` 真正成为总开关（v2 / legacy 可回退）。先只接断言生成与判定，不改提示词其他部分。

### 4.8 安全边界：两边都不生产级，但缺口不同

Harness 的 `SAFETY.zh.md` 明确：开发者预览、未经安全审计、不得视为生产软件；沙箱/审批降低风险但不保证隔离，网络与进程可见性不在 `SandboxMode` 词汇范围内。所以它**诚实标注边界**，而不是声称安全。

本项目的问题不是"标注过度"，而是**默认暴露面**：

- `infra/auth.py:41-47`：鉴权 no-op；
- `backend/session.py` 的 WS 身份无令牌校验；CORS 只有 origin 白名单；
- `code_exec_enabled` 默认 `True`（`infra/config.py:103-105`），而 `tools/python_exec.py:23-30` 自述子进程隔离"不是安全边界"。

**改进点**（P0）：

1. 默认绑定 127.0.0.1，对外服务必须显式开启并加鉴权；
2. 增加一次性审批：`ask` / `never` 两档 + `allowed-once`，无应答即拒绝；
3. `code_exec_enabled` 默认关闭，或至少要求审批；
4. 明确文档化"不是安全边界"，与 Harness 的 SAFETY 声明对齐。

### 4.9 多 Agent、Goal、PTC：可借鉴但不必照搬

- **Subagent**：Harness 把 provider 做成 seam，本地子 Agent 和外部 ACP / dsh-sdk 走同一套 activation API，支持名称树、跨分支消息、steer、中断权限（user / ancestor）、outputSchema、容量与深度上限。本项目 `core/subagents.py` 能力已经很多，但后端绑定在项目内。**先抽 provider 接口，再考虑 ACP**。
- **Goal**：Harness 用 `goal/change` 事件 + CAS revision，phase 与 activation 分离（持久化 vs 进程内）。本项目目标循环在内存里，跨轮靠 message 恢复。若要做"继续上次任务"的可靠语义，CAS revision 是比"塞一条 user 消息"更稳的做法。
- **PTC**：Harness 的 Code Mode 让模型写一段 TypeScript 程序串起多轮工具调用，中间数据留在执行环境，**显著省 token**；但子调用仍回到同一条工具管线，受权限/审批/沙箱约束。本项目有 `python_exec`，但脚本内调用不经过 `ToolHub` 治理。若做"受控 PTC"，关键是**工具代理回调统一管线**，而不是再开一个后门。

### 4.10 本项目已有、不应丢掉的优势

比对不是"谁更像 Harness"。以下内容 Harness 没有同等细致的现成实现，应保留：

1. **L0/L1/L2 意图分层**与混淆集 few-shot（`agents/manager.py`、`core/intent_labels.py`）；
2. **技能版本化 + 回归样例 + 审批发布**（`skills/`、`core/result_validator.py`、`/api/skill-drafts`）；
3. **画像写入的证据校验与敏感检查**（`core/memory_writer.py`）；
4. **中文 CJK 二元组 + FTS5 + RRF 混合召回**（`core/text_match.py`、`core/semantic_memory.py`）；
5. **工具健康度 / 能力缺口记账**（`tools/hub.py`）；
6. **稳定提示词前缀 + 易变块挂 user 末尾**的缓存意识（`agents/prompts.py`），与 Harness 的 cache-safe 思路一致；
7. **异常棘轮、意图/画像评测基线**等工程质量闸门（尽管证据需同步，见 §8.3）。

另外：工作记忆里记录过「独立顶层 `kb/` 包」的约定，但当前工作树**没有 `kb/` 目录**。评审时需确认这是待建、已迁移，还是记忆与实际分叉——不要在错误前提上做知识库设计。

---

## 5. 改进清单（按优先级）

> 每项都写"改什么 / 验收标准 / 主要风险"。这是改进建议，**不是详细设计**；进入实施前按要求另出详细设计文档评审。

### P0 · 先修（可独立验证，不改整体架构）

| 编号 | 改进项 | 验收标准 | 主要风险 |
|---|---|---|---|
| P0-1 | 主链接入断言收敛；`convergence_policy` 真正生效 | `run_goal_loop` 收到 `checks`；`v2`/`legacy` 两套回归结果可对比；`docs/28` 的描述与代码一致 | 断言生成多一次 LLM 调用，延迟上升；需保留 legacy 回退 |
| P0-2 | token 计量接线 | `StepLedger.record_llm()` 拿到真实 usage；`max_tokens` 成为硬约束；trace 能看到每步 token | 部分 provider 不返回 usage，需要估算降级 |
| P0-3 | 原生 function calling + `ToolStep` 快照 | OpenAI/Anthropic 走原生 tool call；不支持的 provider 回退文本计划；请求中工具变更导致 `UNKNOWN_TOOL` 而非幻觉执行 | 双协议并行期提示词分叉 |
| P0-4 | 用户级取消 / steer | WS 增加停止事件；长工具与流式生成可在下一步边界停下；取消不提交半截状态 | 后台任务与队列清理的竞态 |
| P0-5 | 安全默认收紧 | 默认 127.0.0.1；`code_exec_enabled` 默认关闭或需审批；`ask`/`never` 两档一次性审批；SAFETY 文档落地 | 影响现有本地体验；需给出一键开启方式 |

### P1 · 架构级（先详细设计，再分阶段落地）

| 编号 | 改进项 | 验收标准 | 主要风险 |
|---|---|---|---|
| P1-1 | 仅追加 TurnEvent 日志 + 投影 | 一次会话可从事件流重建"模型当时看到的消息"；回放 / fork 可用；现有 DB 仍是投影 | 事件模型设计不当会引入格式迁移负担 |
| P1-2 | 工具执行管线收口到 `ToolHub.call_tool` | 权限、守卫、审批、超时、重试、日志全在一条管线；新增工具无需自己实现治理 | 现有工具行为差异需逐个回归 |
| P1-3 | compaction seam | pressure / overflow 两种触发；先剪枝后摘要；遮蔽而非删除；压缩后请求序列可重建 | 与现有 `session_rollup` 双轨冲突，需明确取舍 |
| P1-4 | LLM / Prompt / Tool 三个 seam | 换一个 provider 实现不改 `core/`；prompt section 可注册、可退役；工具 schema 只暴露必要字段 | 抽象过早导致复杂度上升 |
| P1-5 | 目标状态事件化 | goal 变更带 revision（CAS）；phase 与进程内 activation 分离；跨轮"继续"可恢复 | 与现有 `goal_runner` 双实现并存期 |

### P2 · 长期（按实际痛点触发）

| 编号 | 改进项 | 验收标准 |
|---|---|---|
| P2-1 | Subagent provider seam / ACP | 本地与外部子 Agent 走同一 activation 接口；委派树可跨实现 |
| P2-2 | 受控 PTC | 模型写程序串联工具；子调用仍过统一管线；token 对比有数据 |
| P2-3 | 知识库 ingestion | 明确 `kb/` 是否存在；用户文档可入库、可引用、有 source_ref；与画像隔离 |
| P2-4 | 文档与测试证据同步 | README/ARCHITECTURE 日期与内容一致；测试汇总可复现；过期日志清理 |

---

## 6. 建议落地顺序（每阶段一个闸门）

```mermaid
flowchart LR
  A["P0：接线与默认安全<br/>收敛 / token / 原生工具 / 取消"] --> B["闸门1：回归 + 真实会话对比"]
  B --> C["P1-1：TurnEvent 事件流<br/>只增不改，DB 仍作投影"]
  C --> D["P1-2/3：工具管线 + compaction<br/>策略与执行解耦"]
  D --> E["闸门2：可回放 / 可分叉 / token 可控"]
  E --> F["P1-4/5 + P2<br/>seam / goal / subagent / PTC"]
```

- **闸门 1**：挑 3 个历史失败会话（`docs/31`、超预算轮、工具幻觉轮）做前后对比，确认 P0 修复的是同类问题。
- **闸门 2**：随机抽一轮，能从事件流重建完整模型请求；压缩后能继续对话且 KV 前缀不无谓失效。
- 每阶段**先出详细设计**：模块边界、函数签名、幂等口径、不变量、错误矩阵、测试点、待确认问题。

---

## 7. 待确认问题（评审时需要答案）

1. 本项目是否需要对外开放？若不需要，P0-5 只需"绑定回环 + 文档声明"，不必做完整鉴权。
2. 主链断言从哪里来？是 LLM 生成、技能回归样例，还是用户显式给出？这决定 P0-1 的工作量。
3. 本地模型（Ollama）是否必须支持原生 function calling？若必须，fallback 策略要单独设计。
4. `session_rollup` 与新的 compaction seam 是替换还是并存？旧会话如何迁移？
5. 工作记忆中的 `kb/` 约定对应哪个版本/分支？当前工作树没有该包。
6. 是否接受"事件日志 + 投影 DB"双写期？若不接受，P1-1 需要一次性迁移方案。
7. token 成本归因要不要按用户 / skill / 子 Agent 维度拆？影响 `tokenMeter` 的事件字段设计。
8. 子 Agent 是否真有异构需求（接外部 Agent）？没有的话 P2-1 可以无限期后置。

---

## 8. 证据索引

### 8.1 DeepSeek Harness（官方文档，2026-12-04 读取）

- 仓库：<https://github.com/deepseek-ai/deepseek-harness>（MIT，developer preview）
- 架构：<https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/architecture.zh.md>
- Agent 生命周期：<https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/agent-lifecycle.zh.md>
- 工具执行管线：<https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/tool-execution-pipeline.zh.md>
- 工具子系统：<https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/tools.zh.md>
- 会话 / 事件溯源：<https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/session.zh.md>
- 压缩：<https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/compaction.zh.md>
- 系统提示词：<https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/system-prompt.zh.md>
- 核心 / Agent 句柄：<https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/core.zh.md>
- 沙箱：<https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/sandbox.zh.md>
- 审批：<https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/approval.zh.md>
- 权限预设：<https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/permission-presets.zh.md>
- 子 Agent：<https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/subagent.zh.md>
- Goal：<https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/goal.zh.md>
- 安全声明：<https://github.com/deepseek-ai/deepseek-harness/blob/master/SAFETY.zh.md>

> 第三方资料（如 npm 包数量、PTC 省 token 的实测数字、发布日期）来自百科/评测站，仅作背景，未作为设计结论依据。Harness 官方标注 developer preview 且会有破坏性变更，借鉴机制即可，不要绑定其版本细节。

### 8.2 本项目关键源码位置

| 结论 | 位置 |
|---|---|
| 请求主链 | `backend/websocket_handler.py:156-296`、`core/agent.py:523-582`、`core/agent_turn.py:30-250` |
| 目标循环 | `core/goal_runner.py:409-610`；主链调用未传 `checks` 在 `core/agent_turn.py:98-108` |
| 收敛引擎仅子 Agent 接线 | `core/convergence.py:546`、`core/subagents.py:1413`、`core/agentkit/runtime.py` |
| `convergence_policy` 无读取点 | `infra/config.py:217`（全仓仅定义/注释/docs） |
| StepLedger 无 token 计量 | `core/step_ledger.py:80,89,201`、`core/goal_runner.py:439-443` |
| 无原生 function calling | `infra/providers/base.py:53`、`openai.py:75`、`anthropic.py:103`、`local.py:119`（仅声明） |
| 工具执行与校验 | `tools/hub.py:243-406`、`tools/validation.py:253-311` |
| 路径写守卫 | `core/workspace_paths.py:145-185` |
| 代码执行隔离自述 | `tools/python_exec.py:9-38` |
| 鉴权 no-op | `infra/auth.py:41-47` |
| 上下文裁剪与摘要 | `core/context.py:233-338`、`core/session_rollup.py:100-168` |
| 提示词稳定前缀策略 | `agents/prompts.py:15-29,117-242` |
| 记忆与画像 | `core/memorykit/`、`core/memory_writer.py`、`core/semantic_memory.py` |

### 8.3 已知证据问题（不改代码，仅提示）

- `README.md:107-109` 声称 `980 passed, 3 skipped`，仓库内 `.pytest_final.txt` 尾部却是 `1041 errors`，`.pytest_v11.txt` 无汇总行；`.except_baseline` 与 `ARCHITECTURE.md:461` 数字不一致。
- `ARCHITECTURE.md` / `README.md` 写"当前实现 2026-07-16"，正文却含 2026-12 内容；`README.md:241` 仍描述已删除的 `userToken`。
- `frontend` 无端到端自动化测试（项目文档自承）。

---

## 9. 最后一句

最值得立即动手的不是"插件化重写"，而是**把已经写好的设计接上线**：断言收敛、token 预算、原生工具协议、用户取消、安全默认。这五项做完，再谈事件溯源和 seam，收益路径会清晰得多。
