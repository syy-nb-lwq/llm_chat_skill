# Skill Agent

一个基于 FastAPI + Vue 3 的**本地单用户中文助手 + 自演化技能系统**。
核心目标不是单纯「调用模型」，而是以 `Skill` 为中心把任务拆成：

- `ManagerAgent` 负责分层意图识别、技能选择、工具规划
- `LearningAgent` 负责按 DAG 执行工具任务（重试 / 超时 / 依赖 / 变量替换）
- `OrchestratorAgent` 负责整合工具结果并生成流式回答

> 当前架构基线：**2026-12-23**。完整架构见根目录 [`ARCHITECTURE.md`](ARCHITECTURE.md)（唯一事实源）；
> 方案与详细设计索引见 [`docs/00-总览.md`](docs/00-总览.md)。

## 当前状态

- **唯一用户界面**：Vue 3 前端（`frontend/`，端口 8888）经 `/api/*` + `/pubsub` 接入；
  `Agent.chat()` 是同步适配入口，供脚本与测试复用同一条异步主链路（已无 Streamlit / CLI 入口）
- **单包结构**：代码全部在 `src/llm_chat_skill/`，`python -m llm_chat_skill` 启动；
  `Agent.handle()` 是异步主入口，每次生成唯一 `execution_id`
- **本地单用户**：无登录、无令牌、无 `user_id`；管理接口无鉴权，WS 握手与 CORS 共用 Origin 白名单；
  服务签发 `client_id` 作路由句柄，`session_id` 存浏览器 `localStorage` 用于跨重启续聊
- **会话与并发**：按 `session_id` 复用同一个 `Session`/`Agent`，单队列串行执行；
  dispatcher 只投递不阻塞其他连接；流式增量合并后再推送
- **意图四层**：L0 结构守卫（0 LLM）→ L1 闭集判别（一次 LLM，6 标签 + 置信度）→
  L2 规划（只规划「怎么做」）→ L3 澄清（问一句 + 候选项）；规则只做结构守卫，不猜说法
- **目标循环与预算**：`goal_max_steps` 为主预算，`goal_max_cycles` / 时长为熔断；
  由验收断言驱动收敛，防打转、防烧钱、防只读当完成
- **记忆三层**：工作记忆（轮内）、短期记忆（会话全量落库、可恢复）、长期记忆（用户画像）；
  画像由 **LLM 抽取 + 证据逐字校验**写入，每轮常驻注入 **system prompt**；
  支持「忘掉」并同步清索引；检索为 FTS + CJK 二元组 RRF，向量通道默认关闭
- **技能系统**：YAML / MD 加载、版本不可变、新版本 + 切 active 可回滚；
  发布前跑回归样例；质量台账合账验收样例与线上纠正，低通过率自动降级；
  方法论自增长产出技能草稿，必须人批准才生效
- **工具层**：`ToolHub` 统一注册，默认 20 个内置工具（联网、文件与文档、代码与脚本、
  元工具、产物与视频、子智能体），另可接 MCP 源与 agent 自造工具（跨重启恢复）
- **代码执行安全边界**：`python_exec` 子进程隔离（独立 cwd、`-I`、env 白名单、超时、AST 黑名单）；
  **子进程隔离是崩溃隔离，不是安全边界** — 对外开放前必须关掉 `CODE_EXEC_ENABLED` 或换容器隔离
- **自演化闭环**：隐式（下一轮纠正语）+ 显式（前端 👍/👎）两条信号 → 上一轮重评 →
  撤销成功记录、记为失败、产出改进补丁；`GET /api/memory/stats` 暴露答案采纳率
- **子智能体与分层委派**：按角色能力 + 委派判据拆树，预算树含全部后代，
  批次落 `memory/orchestration.db` 可跨轮续跑与有界返工
- **可观测**：每轮分阶段耗时 `GET /api/traces`；ruff、导入边界、异常棘轮、事件契约四道闸门

测试状态：`pytest --collect-only` 收集 **1664 条**（3 条 `--live` 意图评估集 skip，需真实 key）。
> 在本机跑全量 pytest 时，清理系统临时目录可能被宿主 safe-delete 批量删除保护拦下，
> 影响退出码但不影响用例结果；不要带 `--basetemp` 指向仓库内目录。

## 快速启动

### 1. 本地启动

```bash
pip install -r requirements.txt
copy .env.example .env
```

编辑 `.env`，至少配置 `OPENAI_API_KEY`（本地 Ollama 部署可设 `DEFAULT_PROVIDER=local` 免云 key）。

启动后端：

```bash
python -m pip install -e . --no-deps   # 安装一次（可编辑模式，改代码不用重装）
python -m llm_chat_skill
```

> 不想安装也可以临时指定 `PYTHONPATH`：
> bash `PYTHONPATH=src python -m llm_chat_skill`；
> PowerShell `$env:PYTHONPATH="src"; python -m llm_chat_skill`。
> `pytest` 不受影响（`pytest.ini` 已配 `pythonpath = src`）。

启动前端：

```bash
cd frontend
npm install
npm run dev
```

默认地址：

- 后端：`http://127.0.0.1:8000`（默认仅监听本机。进程环境变量 `LLM_CHAT_BIND_HOST` 可覆盖监听地址，服务没有登录鉴权，请勿直接对外开放。）
- 前端：`http://localhost:8888`

使用 Docker 时，先准备根目录的 `.env`，再在项目根目录运行 `docker compose up --build`。
Compose 只向宿主机回环地址发布 8000 和 8888 端口，容器内的数据目录为 `/app/memory`，
挂载到项目的 `./memory`。旧容器若有尚未导出的会话，请先备份旧容器中的 `/app/memory` 再重建。

## 核心架构

```text
frontend (Vue 3) ──HTTP /api/* + WS /pubsub──▶ api/        接入层
                                              ▼
                                   agents/ + core/runtime/  编排层
                                       ▼             ▼
                                 skills/ + tools/  能力层   core/ 领域支撑
                                       └──────┬──────┘
                                              ▼
                                           infra/  基础设施
```

依赖方向由棘轮强制：`infra` 不依赖上层、`core/agents/tools/skills` 不依赖 `api`、任意模块无循环依赖团。
详见 [`ARCHITECTURE.md`](ARCHITECTURE.md)。

### 主要模块

- `api/app.py` / `api/lifecycle.py` / `api/websocket.py`：应用工厂、启动关闭组合根、PubSub 分发
- `core/runtime/session.py`：按 `client_id`/`session_id` 管理会话，单队列串行，异步 dispose
- `core/runtime/agent.py` + `agent_*.py`：`Agent` 主链与 mixin，`handle()` / `chat()`
- `agents/manager.py`、`core/intents/*`：四层意图与规划
- `core/runtime/goal_runner.py`、`convergence.py`、`budget_tree.py`、`delegation.py`：目标循环、收敛、预算、委派
- `core/subagents/agentkit/`：子智能体契约层与装配组件
- `core/memory/memorykit/`：三层记忆唯一门面
- `skills/`、`tools/`、`infra/`：技能、工具与基础设施

### 前端

- `frontend/src/App.vue`：聊天、流程、技能、补丁、进化、记忆面板整合
- `frontend/src/api/client.js`：唯一 HTTP 出口（超时 / ApiError / 具名接口）
- `frontend/src/websocket.js`：`clientId`（连接句柄）持久化、服务端签发身份 `session_id` 续聊、自动重连
- `frontend/src/events.js`：由 `core/runtime/events.py` 生成的事件常量，禁止手改

## 主要 API

| 分类 | 端点 |
|---|---|
| 基础 | `GET /`、`GET /api/health`、`GET /api/features`、`POST /api/features/self-evolution` |
| 会话 | `GET /api/sessions`、`GET /api/sessions/{id}/messages`、`DELETE /api/sessions/{id}` |
| 技能与教学 | `GET /api/skills`、`GET /api/skills/quality`、`POST /api/skills/reload`、`/api/teachings/*`、`/api/skill-drafts/*` |
| 工具与自演化 | `GET /api/tools`、`/api/tool-proposals/*`、`/api/patches/*`、`GET /api/memory/stats` |
| 记忆 | `GET /api/memories`、`DELETE /api/memories/{id}`、`GET /api/memory/overview`、`GET /api/memory/profile` |
| 产物与观测 | `GET /api/artifacts`、`POST /api/upload`、`GET /api/traces`、`GET /api/reflections` |
| WebSocket | `WS /pubsub`：`init/<conn_id>`、`chat/<conn_id>`、`reset/<conn_id>`、`feedback/<conn_id>`、`ping/<conn_id>` |

完整端点见 [`ARCHITECTURE.md`](ARCHITECTURE.md) §9。

## 开发命令

```bash
pytest -q                              # 全量测试（pytest.ini 已配 pythonpath=src）
python -m ruff check .                 # 代码风格闸门
python -m compileall src/llm_chat_skill
python scripts/check_import_boundaries.py
python scripts/check_except_baseline.py
python scripts/gen_events_js.py --check
```

## 目录概览

```text
src/llm_chat_skill/  Python 单包（src layout）
  api/               FastAPI 路由、生命周期、WebSocket 分发
  agents/            Manager / Learning / Orchestrator / SkillTrainer
  core/runtime/      Agent 主链、目标循环、委派、会话、事件契约
  core/memory/       三层记忆（memorykit/ 门面）与存储实现
  core/intents/      意图分层 L0/L1/L3
  core/skills/       技能质量台账与收割
  core/policy/       工作区守卫、路径解析、异常门面
  core/subagents/    子智能体与 agentkit/
  skills/            技能模型、加载、注册、存储
  tools/             ToolHub、20 个内置工具、工具源
  infra/             配置、路径、Provider、日志、SQLite 连接池与 repos
  launch.py          启动入口（python -m llm_chat_skill）
frontend/            Vue 3 前端
scripts/             事件生成、棘轮、评估与迁移脚本
tests/               pytest
memory/              运行时数据（数据库、审计、经验、补丁、产物）
docs/                方案、详细设计与历史快照
```
