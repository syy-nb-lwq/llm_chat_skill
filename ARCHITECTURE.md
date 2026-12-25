# 架构设计（当前实现）

> **事实源**：本文档描述 2026-12-23 仓库代码中的实际架构，以 `src/llm_chat_skill/` 为准。
> `docs/` 下的编号文档是方案、详细设计与历史评审快照；当两者冲突时，以本文档与代码为准。
> 文档分工：`docs/2x-*-方案.md` 讲「为什么这么分层、分几期」，
> `docs/2x-*-详细设计.md` 讲「照着能直接写代码」，本文档只讲「现在系统是什么样」。
> 架构重整（平铺脚本 → src 单包）的来龙去脉见 `docs/37-架构重整-2026-12.md`。

## 1. 系统定位与边界

一个**本地单用户中文助手 + 自演化技能系统**：以 `Skill` 为中心，由三个业务 Agent 完成
「意图识别与规划 → 工具/DAG 执行 → 结果整合与回答」，并通过用户纠正信号持续沉淀技能与记忆。

| 维度 | 当前事实 |
|---|---|
| 唯一用户界面 | Vue 3 前端（`frontend/`，Vite 端口 8888），经 HTTP `/api/*` + WebSocket `/pubsub` 接入 |
| 同步适配入口 | `Agent.chat()`，供脚本与测试复用同一条异步主链路；**不再有 Streamlit / CLI 目录**（`ui/` 仅余空缓存） |
| 身份与鉴权 | 本地单用户：无登录、无令牌、无 `user_id`；管理接口 `require_auth` 为 no-op；WS 握手与 CORS 共用 Origin 白名单 |
| 数据目录 | 仓库根 `memory/`（不放在 Python 包内），由 `infra/paths.py` 统一锚定；支持 `LLM_CHAT_SKILL_DATA_DIR` 覆盖 |
| 打包与运行 | `pyproject.toml` 声明 setuptools src layout；`python -m llm_chat_skill` 启动，或 `PYTHONPATH=src` 免安装 |

**有意保留的维度**：剥离的只是「用户」维度，多智能体维度仍在 — `agent_id`、
工具归属 `owner_agent_id`、按 `session_id` 的执行目录隔离与工作区写路径守卫。

## 2. 分层与依赖规则

代码位于单包 `src/llm_chat_skill/`，按依赖方向分为五层（箭头表示「可以依赖」）：

```text
                    ┌─────────────────────────────────────────┐
   浏览器 (Vue 3) ──▶│ api/       接入层：REST 路由 / WS / 中间件 │
                    └──────────────────┬──────────────────────┘
                                       ▼
                    ┌─────────────────────────────────────────┐
                    │ agents/ + core/runtime/   编排层         │
                    │ Agent 主链 / Manager / Learning /        │
                    │ Orchestrator / 目标循环 / 委派 / 会话     │
                    └──────┬───────────────────────┬──────────┘
                           ▼                       ▼
        ┌──────────────────────────────┐  ┌──────────────────────────┐
        │ skills/ + tools/   能力层     │  │ core/   领域支撑          │
        │ 技能模型与存储 / ToolHub /    │  │ memory/ intents/ skills/ │
        │ 20 个内置工具 / 工具源         │  │ policy/ subagents/       │
        └──────────────┬───────────────┘  └────────────┬─────────────┘
                       └──────────────┬────────────────┘
                                      ▼
                    ┌─────────────────────────────────────────┐
                    │ infra/     基础设施：配置 / Provider /    │
                    │ 日志 / 路径 / SQLite 连接池与 repos / 错误 │
                    └─────────────────────────────────────────┘
```

由 `scripts/check_import_boundaries.py` 与 `.import_boundary_baseline.json` 强制的规则：

```text
infra  ✗→ api / core / agents / tools / skills     （基础设施只能被依赖）
core   ✗→ api                                      （core 不知道 HTTP 层）
agents ✗→ api
tools  ✗→ api / agents
skills ✗→ api / agents
任意模块之间不得出现循环依赖团（含函数内延迟 import）
```

当前基线：`banned_edges / module_cycles / all_cycles` **全部为 0**。
这条线是 2026-12 架构重整用五期换来的：循环靠「内置工具 bootstrap 登记」、
「`downgrade` 下沉 `infra/errors.py`」、「抽出纯叶子模块」三个结构性改动清零，
不是靠基线放行。

> 旧的「四层：接入 / 编排 / 能力 / 基础设施」说法没有把 `core/` 的领域支撑与 `infra/`
> 分开，也没有表达依赖方向；上面五层图是现行口径。
>
> 可视图：`docs/41-架构图.svg`（五层依赖 + 一轮对话主链路 + `memory/` 数据落点）。

## 3. 运行主链路

### 3.1 启动与关闭

入口 `src/llm_chat_skill/launch.py`（`python -m llm_chat_skill`）启动 uvicorn 跑 `api/app.py:app`；
`api/app.py` 是应用工厂，只做路由注册与中间件，生命周期通过 `_lifespan` 委托给 `api/lifecycle.py`（组合根）。

启动阶段（`lifecycle.startup`）：

1. `config.validate()` fail-fast（本地 provider 不要求云 key）
2. `init_providers_from_config()` 初始化 LLM Provider
3. 启动 Session TTL GC task（每 60s 一次）
4. 注册 ToolHub 的 `builtin` Python 源 + 可选的 MCP 源 → `connect_all()` → `restore_published()` 恢复 agent 自造工具
5. 按 `self_evolution_enabled` 决定是否启动 `SelfReflectLoop`
6. 初始化长期记忆的 embedding（未配 `EMBEDDING_PROVIDER` 时明确降级为 FTS-only）

`api/app.py` 的 `_lifespan` 另外调用 `websocket.register_handlers()`（幂等，只注册一次
`ALL_TOPICS` 订阅）。关闭阶段停止 GC，等待会话队列排空（最多 10 秒），收尾后台任务，再停止 ReflectLoop 并 `ToolHub.disconnect_all()`。

### 3.2 一轮对话

```text
Vue 前端 (frontend/src/websocket.js)
  │ WS topic: init/<conn_id> · chat/<conn_id> · reset/<conn_id>
  │           feedback/<conn_id> · ping/<conn_id>
  ▼
api/websocket.py::dispatcher        ← 只投递，不 await 整轮（ping 走快通道）
  │ DeltaCoalescer 首段直发，后续合并流式增量（320 字 / 0.12s）
  ▼
core/runtime/session_runtime.py::Session.submit()   ← 每 Session 单队列 + 单 worker，串行执行
  ▼
core/runtime/agent.py::Agent.handle()       ← 轮次编排，跨 stage 状态在 TurnContext
  ├─ _begin_turn      身份 / ExecContext / 工作记忆 / 画像 / 能力清单 / trace / 纠正检测
  ├─ _plan_turn       ManagerAgent：L0 守卫 → L1 闭集判别 → L2 规划 / L3 澄清
  ├─ 分流              CLARIFY → 澄清；快捷意图（闲聊 / 教导 / 重试 / 确认）→ 直接回答
  ├─ _execute_goal_loop  run_goal_loop：目标循环 + DAG 工具执行 + 重规划 + 收敛判定
  ├─ _synthesize      OrchestratorAgent 流式回答（ToolCallFilter 过滤幻觉标记）
  ├─ _persist_turn    短期记忆落库 + 后台挂 critic / 技能收割 / 工具自修复（不 await）
  └─ _end_turn        还原 ExecContext、drain 事件、收 trace、工作记忆收尾（失败取证落盘）
```

`Agent` 由五个 mixin 组合，主文件保持编排骨架：

| 模块 | 承担 |
|---|---|
| `core/runtime/agent.py` | 构造、`handle()`、`chat()` 同步适配、事件 emitter、后台任务管理 |
| `core/runtime/agent_turn.py` | `TurnPipelineMixin`：规划、目标循环、回答合成 |
| `core/runtime/agent_intents.py` | `QuickIntentMixin`：快捷意图分流 |
| `core/runtime/agent_memory.py` | `MemoryPersistenceMixin`：画像写入、短期记忆落库 |
| `core/runtime/agent_feedback.py` | `FeedbackMixin`：显式/隐式纠正与重评 |
| `core/runtime/agent_decisions.py` | `DecisionMixin` 负责确认、取消、过期响应和动作范围检查 |

#### 一轮对话的用量和进度

`Agent.handle` 保持字符串返回值，程序调用方可在返回后读取 `agent.last_usage`。WebSocket 的 `message_final.payload.usage` 与历史接口助手消息的 `usage` 字段使用相同格式。旧消息没有用量时不展示数字。SQLite 启动时为 `session_messages` 补充 `usage_json` 列，随消息事务保存。

| 字段 | 含义 |
|---|---|
| `input_tokens` / `output_tokens` / `total_tokens` | 本轮输入、输出及合计。模型有总数时优先使用总数 |
| `calls` | 本轮前台模型请求次数，包括规划、子任务、回答，排除后台画像、评价、技能提炼与修复 |
| `source` | `reported` 厂商报告，`mixed` 部分估算，`estimated` 全部估算，`partial` 请求未完整结束，`none` 未调用模型 |
| `estimated_calls` / `incomplete_calls` | 含估算的请求数、未完整结束的请求数 |

`infra/token_usage.py` 用 ContextVar 隔离并发轮次。模型未提供用量时按文本长度粗估，无法覆盖图片、隐含生成内容或服务端计费规则。统计仅供观察。适配器读取 [OpenAI 最后的用量帧](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)、[Anthropic 累计输出](https://platform.claude.com/docs/en/build-with-claude/streaming)与[缓存输入](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)、[Ollama 的提示词与生成计数](https://docs.ollama.com/api/chat)。

执行期间，`TurnEvents` 按顺序发送进度和回答，慢连接下流式生产者会等待发送。前端 `turnProgress.js` 按轮次和任务 ID 归并事件。进度条表示当前批次已返回结果的任务数，失败也计为已返回。重试单独提示。每条回答可展开查看本次页面会话的过程记录，刷新只恢复消息与用量。

目标循环的步数预算涵盖重规划和实际工具尝试，启用预算树时包含子任务消耗。初次规划、最终回答和后台任务不计入这个步数限制。取消会等待本地异步子任务收尾，已送达外部服务的操作和运行中的同步线程可能继续执行。

**执行标识**：每次 `handle()` 创建 `IdentityContext`（`core/runtime/identity.py`）生成唯一
`execution_id` 与 `turn_id`，`trace_id == execution_id`；`ExecContext`（contextvar）传递
`session_id / execution_id / agent_id` 给工具层决定隔离目录，`TurnContext` 承载单轮跨 stage 状态，
轮末随工作记忆一起释放。

### 3.3 会话与 WebSocket 协议

- `conn_id` 是客户端自带的 topic 路由句柄（每条 WebSocket 连接独立生成），**不是身份**；
- `init` 时服务端签发 `client_id` / `session_id`；`session_id` 存
  `localStorage['skill_agent_session']`，重连带回以恢复会话内容；
- `SessionManager` 维护 `conn_id → client_id` 与 `session_id → Session`：同会话重连复用同一个
  `Session` / `Agent`，否则新旧两个 Agent 会同时写会话库、各自维护摘要基线；
- `chat` / `reset` / `feedback` 都投递到 `Session` 的单队列里串行执行（`Agent.handle()` 依赖
  可变实例状态，两轮交叉会串台）；一个 `Session` 可被多条连接引用，GC 只摘引用，最后一个
  引用消失才 dispose；
- `connection_manager.py` 保存身份索引，旧身份过期只移除仍属于它的连接映射。
  `session_runtime.py` 负责串行执行，每个会话最多排队 8 项。`cancel` 只停止当前身份的聊天。
  `session_service.py` 协调会话获取和删除。删除时先解绑并关闭所有共享运行实例，
  再删除会话记录、待归纳窗口与上传文件。已提取的长期记忆仍按独立的记忆管理规则处理。
- 恢复接口 `/api/session/messages` 默认返回 reset 后最近 200 条消息，按时间正序展示。
  使用响应中的 `next_before_seq` 作为下一页的 `before_seq` 请求更早记录。
- 事件名唯一真相：`core/runtime/events.py` → `scripts/gen_events_js.py` 生成
  `frontend/src/events.js`；`STREAM_EVENTS` 推前端，`AUDIT_EVENTS` 只落
  `memory/audit/`；`tests/test_event_contract.py` 与 `--check` 守住四道契约；
- WS 握手与 CORS 共用 `api/middleware/origin_guard.py` 白名单（默认含前端 8888 端口）；
  服务端事件推送是请求/响应式，`PUSH_TIMEOUT=10s` 兜底客户端不回 ACK 的情况。

## 4. 编排层

### 4.1 三个业务 Agent

| Agent | 位置 | 职责 |
|---|---|---|
| `ManagerAgent` | `agents/manager.py` | 分层意图识别、技能选择、工具任务规划；输出 `PlanResult` |
| `LearningAgent` | `agents/learning.py` | 按 `core/runtime/dag.py::DAGExecutor` 调度工具任务；重试、超时、依赖、变量替换（`${user_input.x}` / `${task.data.x}` / fallback） |
| `OrchestratorAgent` | `agents/orchestrator.py` | 整合工具结果、结合技能方法论与画像生成流式回答、注入近期上下文 |
| `SkillTrainer` | `agents/skill_trainer.py` | 把用户显式教学沉淀为技能版本 |

`ManagerAgent` 已按职责拆出 `agents/prompts.py`（提示词与 schema）、`agents/intents.py`（判别编排）、
`agents/manager_types.py`（数据类型）、`manager_planning.py` / `manager_memory.py` / `manager_shared.py`（mixin 与共享状态）。

### 4.2 意图四层

```text
L0 结构守卫 (core/intents/intent_detector.py)  纯规则，0 LLM，只证明强意图
   ↓ 未定案
L1 闭集判别 (core/intents/llm_judge.py)       一次 LLM 调用，6 标签 + 置信度
   ↓ 低置信 / 缺关键信息
L2 LLM 规划 (agents/manager_planning.py)      只规划「怎么做」，不再输出意图
   ↓ 意图不明
L3 澄清     (core/intents/clarifier.py)       问一句 + 候选项，连续澄清上限 1 轮
```

意图与规划解耦：意图错了不污染规划，规划错了不回写意图，两者可分别评估。
实测规则+LLM 94.7% vs 只有 LLM 97.7%，因此规则退到「结构守卫」，由 `tests/test_intent_architecture.py` 守着不回潮。
L1 可用 `INTENT_MODEL` 指向更快模型，避免每轮多一次主模型往返。

### 4.3 目标循环、收敛与预算

一轮对话不是一问一答：`core/runtime/goal_runner.py::run_goal_loop` 在一轮规划做不完时，
带着已知结果继续规划/执行，直到收敛。术语与闸门（详见 `docs/28-轮次与预算重设计详细设计.md`）：

- `turn / attempt / cycle / step` 四层拆分：「轮」是观测单位，**`goal_max_steps`（默认 120）才是主预算**；
  `goal_max_cycles`（默认 8）与 `goal_time_budget_s`（默认 300s）是熔断，不是预算；
- 收敛由**验收断言**决定（`core/runtime/convergence.py::run_checks` / `all_required_passed`），
  三层判定：L1 断言 / L2 进展（`no_progress_k`）/ L3 策略（默认规则，LLM 自评关闭以省一次调用）；
  预算续借 `auto_grant_steps` 默认 0（如实报告，不擅自烧钱）；
- `core/runtime/step_ledger.py` 记账 LLM 与工具步数，`deliverable_check.py` 校验回答里声称的交付物是否真落盘，
  `budget_tree.py` 让父节点用量包含全部后代。

### 4.4 子智能体与分层委派

工具 `run_subagents` / `subagent_status` / `resume_subagents` 把互不依赖的子目标派出去并行做。
`core/subagents/agentkit/` 是契约层与部分接线的装配组件（接线表见其 `__init__.py`，由
`test_declared_wiring_matches_reality` 守着）：主链直接引用 `roles` / `sources` / `runtime`，
`context` / `memory` / `store` 间接使用，`identity` / `brief` / `blackboard` / `messaging` 由 `runtime` 编排。

- **谁能派活**：`planner / hybrid / worker` 三分类 + `delegate` 硬授权（worker 工具表里没有 `run_subagents`），
  由 `core/runtime/delegation.py::assess()` 打分 + 五条硬否决双向判定「该不该拆」；
- **预算与规模**：委派树深度 `subagent_max_depth=3`、总节点 `subagent_max_tree_nodes=12`、
  并发 3、单超时 90s、预算树默认开；关掉 `subagent_delegate_enabled` 可一行回退到两层；
- **跨轮持久化与返工**：编排批次落 `memory/orchestration.db`（`agentkit/store.py` +
  `infra/db/repos/orchestration.py`），可续跑，验收不过换 `attempt_id` 有界返工。

设计见 `docs/25`、`docs/27`、`docs/28`、`docs/29`，任务清单见 `docs/26`、`docs/30`。

## 5. 能力层

### 5.1 技能系统

位置：`src/llm_chat_skill/skills/`（模型/加载/注册/存储/校验）+ `core/skills/`（质量台账/收割/补丁维护）。

- 技能从 YAML / MD 加载；版本不可变、同名多版本并存（`name@version.yaml`）；`active` 指针显式激活，
  `match()` 只返回 active 版本；支持按名称与按版本删除；
- 更新采用「生成新版本 + 切 active」：写新版本并标 `active: true`，旧版本标 `active: false` 且内容保留，可回滚；
- 发布前跑回归样例（`core/runtime/result_validator.py`），自动发布还需写审计记录；
- `core/skills/skill_quality.py` 合账验收样例通过率与线上被纠正情况，低通过率技能自动降级（不再被 planner 选中），
  数据变好自动恢复；
- `core/skills/skill_harvest.py` 在成功的多步任务后记能力档案，够格才产出**技能草稿**，必须人批准才生效。

### 5.2 工具层与 ToolHub

`tools/hub.py::ToolHub` 统一注册 Python 工具与外部工具源（`tools/sources/` 下 `python_source.py`、`mcp_source.py`），
提供统一调用、参数校验（`tools/validation.py`：必填/未知/类型/enum，未知参数给近似候选）与资源关闭。
每个源维护状态机：`registered → connecting → connected / connect_failed / disconnected`，
由 `GET /api/health` 暴露，单源失败不影响启动与其它源。

默认注册的 **20 个内置工具**（`tools/builtin.py`，按名字幂等）：

| 类别 | 工具 |
|---|---|
| 联网 | `weather_query`、`web_search`、`web_fetch` |
| 文件与文档 | `read_file`、`read_document`、`locate_document` |
| 代码与脚本（受 `CODE_EXEC_ENABLED`） | `python_exec`、`write_script`、`list_scripts` |
| 元工具 / 自增长 | `create_tool`、`list_created_tools`、`report_capability_gap`、`repair_tool`、`tool_health` |
| 产物与视频 | `publish_artifact`、`video_probe`、`video_concat` |
| 子智能体（受 `SUBAGENTS_ENABLED`） | `run_subagents`、`subagent_status`、`resume_subagents` |

此外还可接入 MCP 工具源（`MCP_SERVERS`）与 agent 自己发布的声明式/脚本工具（重启后由 `restore_published` 恢复）。
规划器的工具枚举从 `ToolHub` 动态生成，新工具可被选中。

**安全边界**：`python_exec` 用子进程隔离（独立 cwd、`-I`、env 白名单拿不到 API key、超时、AST 黑名单）；
**子进程隔离是崩溃隔离，不是安全边界** — 对外开放前必须关掉 `CODE_EXEC_ENABLED` 或换成容器隔离。
MCP 服务器是第三方进程，只应由管理员配置。

## 6. 记忆三层

记忆按「它回答什么问题」分三层，不按存储时效性分。主链只认 `core/memory/memorykit/`
的三个门面，不直接摸底层 store。

| 层 | 回答的问题 | 生命周期 | 载体 | 唯一入口 |
|---|---|---|---|---|
| **工作记忆** | 这一轮做到哪了？ | 单轮，轮末即弃 | 进程内对象（不落库） | `memorykit/working.py` |
| **短期记忆** | 这次会话说过什么？ | 会话，跨重启 | `memory/sessions.db` | `memorykit/short_term.py` |
| **长期记忆** | 这个人是谁 / 什么做法长期有效？ | 永久 | `memory/semantic_memory.db` + `memory/*` | `memorykit/long_term.py` |

### 谁写、谁读（硬约束）

| 层 | 谁**可以**写 | 谁**可以**读 | 禁止 |
|---|---|---|---|
| 工作记忆 | Agent 主链、SubAgentPool（本轮内） | 重规划、回答生成、goal loop | 跨轮复用；注入 prompt 以外的持久化 |
| 短期记忆 | **只有**会话层（`Context.sink` 落库路径） | 会话恢复、会话内检索、`/api/sessions` | 工具 / 子智能体 / critic 写；把摘要当长期事实 |
| 长期记忆 | **只有**后台写入器（`MemoryWriter` / `Critic` / `SkillQuality`） | 轮首装配一次（画像 ≤400 字常驻）、规划前 hints | 工具内写画像；每轮全量注入；同步阻塞回答 |

唯一允许的流向是**单向沉淀**：

```text
工作记忆 ──轮末──> 短期记忆（消息原文）──抽取──> 长期记忆（画像 / 经验）
```

反向全禁：画像不写回短期；一次工具输出不改画像；会话里的一句话不被当长期知识注入。

**工作记忆槽位**（跨模块约定，改名先改此表）：`plan`、`tool_results`、`findings`、
`subagent:<task_id>`、`failure`；单值 4k 字符、最多 200 槽；**只在本轮失败时** `dump()` 到
`memory/turns/<execution_id>.json` 取证，其余轮末 `clear()`。

**短期记忆**：全量保留、不设过期不删除；存储与注入分离 — 注入时按 token 预算裁成
「滚动摘要 + 最近 N 轮原文 + 本轮输入」（`core/memory/session_memory.py` + `session_rollup.py`），
会话内检索用 Python 侧 CJK 二元组打分。

**长期记忆由三个子库组成，但只有一个入口**：

| 子库 | 存什么 | 载体 | 写入方 |
|---|---|---|---|
| 画像 | 偏好 / 习惯 / 方法 / 雷区 / 事实 | `MemoryDB`（`semantic_memory.db` 的 `memories` 表，FTS + 向量） | `MemoryWriter`（LLM 抽取 + 证据逐字校验，异步） |
| 经验 | 失败诊断、成功模式、待审补丁 | `MemoryStore`（`experience` 表，一条一行、原文在 `payload`） | `ExecutionCritic`、`Reflect` |
| 台账 | 技能通过率（验收 + 线上被纠正） | `memory/skills/quality.jsonl` | `SkillQualityStore` |

画像**常驻注入**（不是按需召回），同时进 L2 规划提示词与回答生成的 system prompt —
后者是「说话方式偏好」真正生效的地方。检索为 FTS5 + CJK 二元组进 RRF；
向量通道默认关闭（没配 `EMBEDDING_PROVIDER` 时，合成随机向量比不检索更差）。

**SQLite 统一入口**：`infra/db/pool.py::connect()` 提供 WAL + `busy_timeout`；
SQL 纯函数收口在 `infra/db/repos/{experience,memories,sessions,orchestration}.py`（一表一 repo）。
两份长期存储不是副本、不做合并，同库不同表便于「画像 ⋈ 经验」联查与单文件备份。

## 7. 自演化闭环

```text
用户纠正（隐式：core/runtime/correction.py 规则检测下一轮纠正语，关联上一轮 execution_id；
          显式：前端 👍/👎 → WS topic feedback/<conn_id>）
  └─▶ 上一轮重评：撤销成功记录、记为失败、生成改进补丁 (core/runtime/critic.py)
        ├─▶ 补丁审批（POST /api/patches/{id}/approve）→ 生成新技能版本 + 切 active
        ├─▶ 技能质量台账更新 → 低通过率自动降级
        └─▶ 指标 adoption_rate（GET /api/memory/stats）
```

- 纠正检测是**纯规则**：误判会污染长期记忆，宁可漏判也不用 LLM；
- 轮末 `_persist_turn` 把画像归纳、工具自修复、技能收割、`ExecutionCritic` 全部挂后台
  （`_spawn_background`，持引用防 GC），**不 await** — 会话队列是串行的，await 会让下一条消息
  等上一轮的附加价值任务跑完（实测 13s）；
- `SelfReflectLoop`（`core/runtime/reflect.py`）按 `self_evolution_enabled` 启停，产出反思报告。

## 8. 契约、策略与安全边界

| 机制 | 唯一落点 | 要点 |
|---|---|---|
| 事件契约 | `core/runtime/events.py` → `frontend/src/events.js` | 后端只写 `EV_*`、前端只用 `EV.*`；四道契约测试 + `gen_events_js.py --check` |
| 异常策略 | 实现 `infra/errors.py::downgrade`，门面 `core/policy/exception_policy.py` | 三类：可降级（`downgrade` 记 debug 走默认值）/ 必须冒泡 / 必须重试；禁止 `except Exception: pass`；`scripts/check_except_baseline.py` 棘轮当前 373 处，只降不升 |
| 写路径守卫 | `core/policy/workspace_paths.py::guard_write` | 所有写进 `memory/workspace/` 的代码共用一份判据：realpath 在根内（挡软链）、禁 `..`/盘符/ADS 冒号、`_run/` `agents/` `tools/` 不接收产物；错误按 `WorkspacePathError.code`（`bad_rel`/`reserved`/`escape`）分流，不解析中文文案；产物被拒写 `artifacts_skipped`，不判整轮失败 |
| 来源白名单 | `api/middleware/origin_guard.py` | CORS 与 WS 握手共用；本地单用户无鉴权，这是唯一的浏览器侧边界 |
| 路径锚点 | `infra/paths.py` | `REPO_ROOT` / `DATA_ROOT` / `MEMORY_DIR` / `SOUL_PATH` 唯一来源；`tests/test_paths.py` 禁止再写 `parent.parent / "memory"` |
| 事件与日志编码 | `infra/logger.py` | 全仓 UTF-8（无 BOM、LF）；`_Utf8Stream` 包装 stdout 防 Windows 中文乱码 |

## 9. REST API 与数据目录

`api/app.py` 注册 8 个路由模块 + `/pubsub`，按模块划分：

| 模块 | 主要端点 |
|---|---|
| `routes/health.py` | `GET /`、`GET /api/health`、`GET /api/features`、`POST /api/features/self-evolution` |
| `routes/sessions.py` | `GET /api/sessions`、`GET /api/session/messages`、`GET /api/sessions/{id}/messages`、`DELETE /api/sessions/{id}` |
| `routes/traces.py` | `GET /api/traces` |
| `routes/memories.py` | `GET /api/memories`、`DELETE /api/memories/{id}`、`GET /api/memory/stats`、`/api/memory/overview`、`/api/memory/profile`（及删除） |
| `routes/reflections.py` | `GET /api/reflections`、`POST /api/reflections/request` |
| `routes/skills.py` | `GET /api/skills`、`GET /api/skills/quality`、`POST /api/skills/reload`、按名称/版本删除、教学会话与技能草稿审批 |
| `routes/tools.py` | `GET /api/tools`、工具提案审批、能力缺口/健康度、补丁审批、`GET /api/competences` |
| `routes/artifacts.py` | `GET /api/artifacts`、`GET /api/artifacts/{name:path}`、`POST /api/upload`、`GET /api/uploads/{session_id}/{name}` |
| `websocket.py` | `WS /pubsub` |

前端只有一个 HTTP 出口 `frontend/src/api/client.js`（超时 / ApiError / 具名接口），页面里不写裸 `fetch`。

数据目录（仓库根 `memory/`）：`sessions.db`（短期记忆）、`semantic_memory.db`（长期记忆·画像）、
`orchestration.db`（编排批次）、`kb_demo.db`（知识库 demo）、`audit/`、`failures/`、`successes/`、
`reflections/`、`skill_patches/`、`skills/quality.jsonl`、`turns/`（失败取证）、`teachings/`、`tools/`、`workspace/`、`uploads/`。
`soul/SOUL.md` 是可选的 soul 配置（`soul_enabled` 默认关）。

## 10. 配置与可观测

配置集中在 `infra/config.py`（pydantic-settings，读仓库根 `.env`），`config.validate()` 启动时 fail-fast。
主要开关分组：

- **Provider / Embedding**：`DEFAULT_PROVIDER`、`OPENAI_API_KEY`、`EMBEDDING_PROVIDER`（空 = FTS-only）
- **安全**：`CODE_EXEC_ENABLED`、`MCP_ENABLED`、`CORS_ALLOWED_ORIGINS`
- **能力**：`TOOL_CREATION_ENABLED`、`TOOL_REPAIR_ENABLED`、`SKILL_HARVEST_ENABLED`、`SELF_EVOLUTION_ENABLED`、`SEMANTIC_MEMORY_ENABLED`
- **目标循环与收敛**：`GOAL_LOOP_ENABLED`、`GOAL_MAX_STEPS`、`GOAL_MAX_CYCLES`、`GOAL_TIME_BUDGET_S`、`CONVERGENCE_POLICY`、`AUTO_GRANT_STEPS`
- **子智能体**：`SUBAGENTS_ENABLED`、`SUBAGENT_DELEGATE_ENABLED`、`SUBAGENT_MAX_DEPTH`、`SUBAGENT_MAX_TREE_NODES`、`SUBAGENT_BUDGET_TREE_ENABLED`、`ORCHESTRATION_PERSIST_ENABLED`
- **意图**：`INTENT_L1_ENABLED`、`INTENT_L1_THRESHOLD`、`INTENT_MODEL`、`PLANNER_STREAM_ENABLED`
- **兼容字段**：`OWNER_TOKEN` / `SESSION_SECRET` 已废弃不再生效

可观测：`core/runtime/trace.py` 记录每轮分阶段耗时落 `memory/audit/traces.jsonl`
（`scripts/trace_report.py` 汇总，`GET /api/traces` 查询）；`core/runtime/step_ledger.py` 与
`budget_tree.py` 记账步数与预算。

CI / 本地闸门：

```bash
python -m pytest -q                          # pytest.ini 配 pythonpath=src
python -m ruff check .                       # E4/E7/E9/F 零告警
python scripts/check_import_boundaries.py    # 分层依赖 + 循环依赖棘轮
python scripts/check_except_baseline.py      # except Exception 只降不升
python scripts/gen_events_js.py --check      # 事件契约同源
```

## 11. 当前设计取舍与已知限制

### 已收口的关键决策

- 单一 `src/` 包 + 依赖棘轮，循环依赖团清零；路径锚点、SQLite 连接池与 repos 统一
- 同步与异步入口统一（`Agent.chat()` 复用同一事件循环，避免工具 HTTP 连接池跨 loop 失效）
- 会话跨连接稳定 + 单队列串行 + dispatcher 只投递不执行；WS 事件增量合并
- 意图识别解耦为四层，规则退回结构守卫；规划器工具枚举从 `ToolHub` 动态生成
- 记忆三层收口到 `memorykit/`，单向沉淀；长期记忆中文检索可用（FTS + CJK + RRF），向量默认关
- 自演化有真实质量信号（隐式 + 显式纠正）、补丁回归校验、版本化发布与技能质量降级
- 工作区写路径守卫统一判据；产物被守卫拒绝不判整轮失败
- 工程质量闸门齐全（ruff、依赖边界、except 棘轮、事件契约、需求上界与 lock）

### 仍然存在的限制

- `Session` 是进程内实现（TTL GC），重启丢失内存态；但会话内容全量落库、可恢复
- 长期记忆面板已做（列出、分类、逐条/全部忘掉、显示正在注入的内容），但没有「这条记忆来自哪句话」的溯源展示
- 画像抽取是 LLM + 证据校验，召回率天花板在于「用户没说出口的偏好」抽不出来
- 没有多用户隔离；本地单用户形态可接受，对外开放前必须补齐鉴权并关掉 `CODE_EXEC_ENABLED`
- 答案质量与澄清质量仍无真机基线（L1 意图与画像抽取已有，按分布多遍跑取最差一遍做闸门）；换模型须重跑
- L1 判别每轮多一次 LLM 调用（可用 `INTENT_MODEL` 指向快模型）
- 会话内检索是 Python 侧 CJK 二元组打分，十万级消息后需换专用向量索引
- 第三方 WS 客户端必须回 RPC ACK；不回时每条事件多等 `PUSH_TIMEOUT=10s`
- 前端没有端到端自动化测试；`docs/` 下编号文档仍有部分历史描述（见 `docs/00-总览.md` 的「历史快照」标注）

## 12. 目录摘要

```text
src/llm_chat_skill/         Python 单包（src layout，可 pip install -e . --no-deps）
  __init__.py / __main__.py 包入口（python -m llm_chat_skill）
  launch.py                 唯一启动入口：uvicorn 跑 api.app.app
  api/                      接入层：app.py / lifecycle.py / websocket.py / routes/* / middleware/
  agents/                   三个业务 Agent + SkillTrainer + 提示词与意图编排
  core/runtime/             Agent 主链与 mixin、Context、DAG、目标循环、收敛、委派、
                            预算树、会话、事件契约 events.py、trace、critic、reflect
  core/memory/              三层记忆（memorykit/ 是唯一门面）+ 画像/经验/检索实现
  core/intents/             L0 detector / L1 llm_judge / L3 clarifier / 标签定义
  core/skills/              技能质量账本、方法论收割、补丁维护
  core/policy/              工作区守卫、路径解析、能力清单、工具健康与自修复、异常门面
  core/subagents/           子智能体运行时与 agentkit/ 契约层
  skills/                   技能模型、加载、注册、存储、校验（含 user/*.yaml）
  tools/                    ToolHub、20 个内置工具、参数校验、sources/（Python 与 MCP）
  infra/                    配置、路径、Provider、日志、errors、db/pool.py + repos/
frontend/                   Vue 3 前端（HTTP 统一走 src/api/client.js，事件统一走 src/events.js）
scripts/                    事件生成、依赖/异常棘轮、评估与迁移脚本
tests/                      pytest（pytest.ini 里 pythonpath=src，无需安装即可跑）
memory/                     运行时数据（SQLite 库、审计、经验、补丁、产物）
docs/                       方案、详细设计与历史快照（索引见 docs/00-总览.md）
```
