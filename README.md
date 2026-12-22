# Skill Agent

一个基于 FastAPI + Vue 3 的多 Agent 编排项目。核心目标不是单纯“调用模型”，而是把任务拆成：

- `ManagerAgent` 负责识别意图、选择技能、规划工具
- `LearningAgent` 负责执行工具与 DAG
- `OrchestratorAgent` 负责整合工具结果并生成最终回答

当前日期基线：2026 年 7 月 16 日。

## 当前状态

- 主链路可用：`FastAPI + WebSocket + Vue` 已打通
- `Streamlit / CLI` 入口可用：通过同步 `Agent.chat()` 适配层调用异步主链路
- 技能支持 YAML 持久化、版本化删除、按名称删除、审批后更新
- 技能更新生成新版本并切 `active`，旧版本保留可回滚
- 工具层已统一到 `ToolHub`
- `weather_query` 与 `web_search` 都是异步实现
- 自演化面板已接入真实后端接口，不再依赖前端本地假状态
- 每次 `handle()` 生成唯一 `execution_id`，同 session 多轮失败记录不互相覆盖
- 规划器的工具枚举从 `ToolHub` 动态生成，MCP / 自注册工具可被选中
- **本地单用户**：项目跑在使用者本地，只有他一个人 —— 没有多用户隔离、没有令牌、没有登录
- WebSocket 身份由服务端签发，`client_id` 不再由客户端自带；`session_id` 存 localStorage 用于跨重启续聊
- 补丁发布前跑回归样例；自动发布还需通过静态校验并写审计记录
- 意图识别的三处关键词误伤已修（结构化正则 + 元问题识别）
- 意图识别已分层：L0 守卫层（0 次 LLM）→ L1 闭集判别（一次 LLM 调用，6 标签 + 置信度）
  → L2 规划（不再输出意图）→ L3 澄清（意图不明时问一句 + 候选项按钮）；
  低置信升级 L2 兜底，分类失败不拖垮链路
- 意图评估可量化：`scripts/intent_eval_nightly.py` 出混淆矩阵 + 审计文件
- **记忆分两层**（按"记的是什么"划分，不按时效）：
  - **短期记忆 = 会话内容**：全量落库、不设过期；服务重启 / 浏览器刷新后能接着聊
  - **长期记忆 = 用户画像**：`preference/habit/method/constraint/fact` 由 **LLM 抽取 + 证据校验**写入，
    **每轮常驻注入**（≤400 字符，进 **system prompt**，闲聊轮同样生效）；
    「忘掉这件事」软删除并同步清索引
- 长期记忆与画像是**全局**的（单用户），按 `scope` + `agent_id` 分层隔离而不是按用户
- **检索链路对中文可用**：FTS5 切不开汉字，长期记忆另有一条 CJK 二元组通道
  （与 FTS 一起进 RRF 融合）
- **向量检索默认关闭**：没配 `EMBEDDING_PROVIDER` 就只用 FTS + 常驻注入 ——
  随机向量做语义检索比不检索更差，宁可不开
- **每轮分阶段耗时可观测**：`scripts/trace_report.py` + `GET /api/traces`
- **SQLite 走 WAL**：并发写不会 `database is locked`
- **「回答不对」进得去了**（自演化闭环的关键）：
  - 隐式：下一轮输入命中纠正语（不对/应该是/重来…）→ 自动关联上一轮 `execution_id`
  - 显式：前端每条回答有 👍/👎 按钮 → WS topic `feedback/<client_id>`
  - 纠正触发**上一轮重评**：撤销它的"成功"记录，记为失败并生成改进补丁
  - 新指标**答案采纳率** `adoption_rate = 1 − 被纠正轮数/评估轮数`（`GET /api/memory/stats`）
  - 纠正检测是**纯规则**（误判会污染记忆库，宁可漏判，不用 LLM）
- **技能也有可信度台账**（`src/llm_chat_skill/core/skills/skill_quality.py`）：
  - 两类信号合账：验收样例（离线）+ 线上被纠正情况（真实）
  - 低于阈值**自动降级** —— 不再被 planner 选中；数据变好自动恢复
  - `GET /api/skills/quality` 看每个技能的通过率，前端显示「通过率 xx%」徽章
- **能写脚本、能跑脚本**（`python_exec` / `write_script`）：
  - 子进程隔离执行：独立 cwd、`-I` 隔离模式、**env 白名单(子进程拿不到 API key)**、超时、AST 静态黑名单
  - **子进程隔离 = 崩溃隔离,不是安全边界**——若要对外开放，必须关掉 `CODE_EXEC_ENABLED` 或换容器隔离
- **自演化链路存储自愈**(目录被外部删了也不报错);
  落盘失败**只记日志不影响用户拿答案**
- **用户看得见、也删得掉自己的记忆**（「🧠 记忆」面板）：
  - 列出“系统记住了我什么”,分类过滤,逐条忘掉 / 全部忘掉
  - 同时显示**此刻正在影响你回答的内容**(已注入那段文本)
  - **本地单用户**：记忆与画像属于本机使用者，无跨用户隔离问题
- **能读文件**（`read_file`）：
  - 源码 / 配置 / 日志 / 数据这类**文本文件**直接读，返回带行号的内容
  - **单个文件上限 10MB**——超了明确报错，不做“只读一半当全文”
  - 大文件用 `start_line` / `end_line` 分段读，截断时会告诉 agent 从哪行续
  - 相对路径依次尝试：当前目录 → 工作区执行目录 → 工作区根目录
  - 二进制/文档文件会**指对工具**（PDF/Word/Excel → `read_document`）
  - 凭据类文件（`.env` / `*.pem` / `*.key`）里的密钥值**先打码再返回**
- **能读文档，能引用原文**（`read_document` / `locate_document`）：
  - docx / xlsx / pptx / pdf / md / csv / html → 带锚点的 markdown
  - **锚点带位置**（如 `[B7 p.3]` / `[B2 数据|A1:C3]`）——LLM 引用后用户可核对
  - **扫描件 PDF 明确报错**（没有文本层）,不会返回空内容让模型瞎猜
- **MCP 工具源**——并发调用也不会冲突(JOSN-RPC over 单管道的
  专职读协程 + 按 id 分发响应);实机并发 15 个调用全成功
- **联网搜索 + 网页抓取**（`web_search` / `web_fetch`）：
  - 优先用 **DeepSeek 自研搜索**（`/v1/tools/search` + `/v1/tools/fetch`），
    公开引擎（duckduckgo/mojeek/bing）兜底
  - 工具可链式调用：`${t1.data.results[0].url}` 占位符 + `depends_on`
- **方法论自增长**：做成一件多步任务后，自动把过程提炼成技能草稿
  （真实工具链 + 自动回归样例），人批准才生效（`/api/skill-drafts`）
- **目标循环（不是一问一答）**：一轮没做完就带着已知结果再规划一轮，
  直到规划层明确说「达成」；`docs/15` 有设计，四道闸防死循环/烧钱/打转/失败被吞
- **子智能体并行**（`run_subagents`）：把互不依赖的子目标派出去并行做，
  独立上下文、只回结论；主智能体可查状态（`subagent_status`），
  前置防护：深度 1 / 并发 3 / 单个超时 90s
- **agent 能自己造工具**（`create_tool`）：
  - 声明式 HTTP 工具（给 URL 模板 + 参数）或代码工具（直接写 Python）
  - 静态校验 → 风险分级 → **真跑测试用例** → 发布，本轮/下一轮就能用
  - **只读工具自动生效**；写操作 / 带密钥的需人工批准（`/api/tool-proposals`）
  - **跨重启恢复**，能力不会因为重启而丢失
- **生成的文件/视频能直接下载预览**：`/api/artifacts`（带鉴权 + 防路径穿越）,
  聊天气泡下方列出「生成的文件」
- **流式增量合并**：上千个 `message_delta` 合成 1～4 次推送，顺序不乱
- **刷新页面不丢对话**：前端重连后自动拉回本会话历史
  —— 会话内容本来就是全量保留的，只是之前没取
- **能接 MCP 工具源**（现成的文件/网页/浏览器/Git/数据库工具）：
  - 配置 `MCP_SERVERS` 即可用;单个服务器连不上不影响其它也不影响启动
  - MCP 服务器是第三方进程 → **只应由管理员配置**
- **意图识别只由 LLM 判定，不用规则猜说法**：
  - 实测（130 条标注）：规则+LLM **94.7%** vs 只有 LLM **97.7%** —— 规则在拖低准确率
  - 规则退到「结构守卫」：只判空输入，其余全部走 L1（`src/llm_chat_skill/core/intents/llm_judge.py`）
  - 架构契约由 `tests/test_intent_architecture.py` 守着，防止规则偷偷回来
- **有真机基线了**（DeepSeek `deepseek-flash`）：
  - L1 意图：开发集 38 条 **100%**，留出集+封存集（95 条）**96.3%**
  - 画像抽取：**LLM 抽取 + 证据逐字校验**（编造的证据对不上原话就丢弃）
  - 基线是**分布**：`--repeat` 多跑几遍，用最差的一遍做闸门

测试状态：

- `980 passed, 3 skipped`（skipped 为 `--live` 意图评估集的 LLM 通道，需真实 key）

## 快速启动

### 1. 本地启动

```bash
pip install -r requirements.txt
copy .env.example .env
```

编辑 `.env`，至少配置：

```env
OPENAI_API_KEY=your-key
```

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

- 后端：`http://localhost:8000`
- 前端：`http://localhost:3000`

## 核心架构

> 完整架构见根目录 [`ARCHITECTURE.md`](ARCHITECTURE.md) —— 当前架构的唯一事实源；
> 历史评审快照（含一轮对话调用链、三条自增长回路的原始分析）在
> [`docs/archive/16-架构说明.md`](docs/archive/16-架构说明.md)。

### 后端接入层

- `src/llm_chat_skill/api/app.py`
  - REST API
  - WebSocket / PubSub 路由
  - 启动时配置校验、Provider 初始化、ToolHub 初始化
  - 关闭时后台任务和工具资源回收
- `src/llm_chat_skill/api/websocket.py`
  - `init/chat/reset/ping` 事件分发
- `src/llm_chat_skill/core/runtime/session.py`
  - 按 `client_id` 管理会话
  - 支持异步 dispose 回调

### 编排层

- `src/llm_chat_skill/core/runtime/agent.py`
  - 聚合 Manager / Learning / Orchestrator / DAG / Critic
  - `handle()` 是异步主入口
  - `chat()` 是同步适配入口
- `src/llm_chat_skill/agents/manager.py`
  - 四层意图编排：L0 守卫层 → L1 闭集判别 → L2 规划 → L3 澄清
  - LLM 规划只负责"怎么做"，不再输出意图
- `src/llm_chat_skill/core/intents/intent_labels.py`
  - 意图闭集（6 标签）与任务子类（6 种）、标签定义 / 正例 / 易混反例
- `src/llm_chat_skill/core/intents/llm_judge.py`
  - L1 闭集分类器：一次 LLM 调用，输出标签 + 置信度 + 槽位
- `src/llm_chat_skill/core/intents/intent_detector.py`
  - L0 守卫层：结构化规则，只"证明强意图"，不定案就交 L1
- `src/llm_chat_skill/core/intents/clarifier.py`
  - L3 澄清层：意图不明时生成**一个**带候选项的问题（连续澄清上限 1 轮）
- `src/llm_chat_skill/core/memory/memory_writer.py`
  - 用户画像写入管线：**LLM 抽取**（证据校验）→ 敏感检查 → 去重/冲突 → 入库
- `src/llm_chat_skill/core/memory/semantic_memory.py`
  - 长期记忆混合检索（向量 + FTS + CJK，RRF 融合）、画像常驻注入块、遗忘
- `src/llm_chat_skill/core/memory/text_match.py`
  - CJK 二元组切分与命中打分（FTS5 切不开汉字，长期记忆检索靠它）
- `src/llm_chat_skill/core/runtime/trace.py`
  - 每轮分阶段耗时记录（plan / tools / generate / first_token / total）
- `src/llm_chat_skill/infra/db/pool.py`
  - SQLite 连接工厂：WAL + `busy_timeout`（并发写的前提）
- `src/llm_chat_skill/core/runtime/correction.py`
  - 用户纠正检测（纯规则）：识别「不对/应该是/重来/太啰嗦」等纠正语，
    并要求存在上一条非空回答才判定为纠正
- `src/llm_chat_skill/core/skills/skill_quality.py`
  - 技能质量账本：验收样例通过率 + 线上采纳率 → 低通过率技能自动降级
- `src/llm_chat_skill/agents/learning.py`
  - DAG 执行
  - 重试、超时、变量替换
- `src/llm_chat_skill/agents/orchestrator.py`
  - 流式响应
  - 上下文整合
  - **用户画像进 system prompt**（回答风格偏好在这里才真正生效）

### 能力层

- `src/llm_chat_skill/skills/`
  - 技能加载、匹配、版本管理、持久化更新
  - 技能 YAML 可带 `regression:` 回归样例，发布新版本前用它验证没有退化
- `src/llm_chat_skill/tools/`
  - `weather_query`
  - `web_search`
  - `ToolHub` 统一管理与关闭资源

技能 YAML 的回归样例格式：

```yaml
name: demo
version: 1.0.0
capability: 演示用能力描述
method: 演示方法论
patterns: [demo]
examples: [示例]
regression:
  - name: 北京明天天气
    input:
      user_input: "北京明天天气"
    expect:
      tool: weather_query   # 必须调用到的工具
      success: true         # 所有工具都应成功
      contains: ["天气"]     # 输出中应出现的子串
      output_keys: ["code"] # 工具结果 data 中应存在的键
```

### 前端

- `frontend/src/App.vue`
  - 聊天、流程、技能、补丁、进化面板整合
- `frontend/src/websocket.js`
  - `clientId`（连接句柄）持久化
  - 服务端签发的会话身份（`session_id`）随 `chat` / `reset` 一起带上
  - `userToken`（长期用户凭证）持久化并在 `init` 时回传，服务端据此认出同一个用户
  - 自动重连
- `frontend/src/components/EvolutionDashboard.vue`
  - 调用真实 API：
    - `GET /api/features`
    - `POST /api/features/self-evolution`
    - `GET /api/reflections`
    - `POST /api/reflections/request`

## 主要 API

### 基础

- `GET /`
- `GET /api/health`
- `GET /api/features`
- `POST /api/features/self-evolution`

### 技能

- `GET /api/skills`
- `DELETE /api/skills/{name}`
- `DELETE /api/skills/{name}/{version}`
- `POST /api/skills/reload`

### 工具

- `GET /api/tools`

### 用户（本地单用户，兼容旧端点）

- `GET /api/users` —— 始终返回唯一的本地用户

### 会话内容（短期记忆）

- `GET /api/sessions` —— 列出会话
- `GET /api/sessions/{session_id}/messages` —— 取会话消息
- `DELETE /api/sessions/{session_id}` —— 删除会话及其内容

### 自演化

- `GET /api/patches`
- `POST /api/patches/{patch_id}/approve`
- `POST /api/patches/{patch_id}/reject`
- `GET /api/memory/stats`
- `GET /api/reflections`
- `POST /api/reflections/request`

## 这轮已修复的问题

- `Streamlit / CLI` 调用不存在的 `Agent.chat()` 导致入口失效
- 启动配置校验只记日志不 fail-fast
- 补丁审批只改内存、不落盘
- 技能删除直接操作 `_registry` 内部结构
- 自演化面板只用 `localStorage` 假装切开关
- `web_search` 内部使用同步请求阻塞事件循环
- 工具关闭路径缺失
- `Agent` 没有同步入口 `chat()`，CLI / Streamlit 实际不可用（已补适配层）
- `trace_id` 在 `__init__` 生成，同 session 多轮失败记录互相覆盖（改为每次 `handle()` 生成 `execution_id`）
- 执行记录缺真实工具名 / retry / fallback / latency（`build_execution_context` 支持 `task_specs`）
- 工具结果 `meta` 缺 `attempts` / `latency_ms` / `timeout_s` / `fallback_to`
- `src/llm_chat_skill/infra/auth.py` 完全没接线（历史问题；鉴权体系后来整体移除，见「本地单用户化」）
- 规划 schema 硬编码工具枚举，MCP / 自注册工具无法被选中（改为从 `ToolHub` 动态生成）
- 补丁审批原地改写技能 YAML，破坏版本历史（改为生成新版本并切 `active`）
- 技能删除用通配符匹配，`delete demo` 会连 `demo2` 一起删掉（改为精确文件名匹配）
- `tests/conftest.py` 写入的是过期变量名 `LLM_API_KEY`，导致后端测试整片报错
- `_complete_teaching()` 把助手追问当用户消息回写 context，污染多轮教学
- `client_id` 由客户端自带并直接当会话键（改为服务端签发）
- 高置信度补丁跳过校验直接落盘（改为必须过静态校验 + 回归样例 + 审计记录）
- 补丁审批不跑新旧样例，新版本可能带病上线（审批前先在内存里算候选版本并校验）
- 每次 WebSocket 连接都重新生成身份，长期记忆按连接碎片化（改为按 `session_id` 累积）
- 技能管理关键词裸子串匹配，`查看北京天气` 被判成技能管理（改为结构化正则）
- 教导关键词含 `要`/`遇到`/`以后` 等泛词，`遇到雨天要带伞` 被判成教导（改为结构化正则 + 排除规则）
- 工具关键词把 `搜索` 当强词，`搜索是一个动词吗` 被判成搜索任务（拆强弱关键词 + 元问题拦截）
- 会话内容只在内存里，服务重启 / 浏览器刷新后上下文全丢，"回来继续问答"无法实现
  （新增 `src/llm_chat_skill/core/memory/session_memory.py` 全量落库 + 会话恢复 + 归属校验）

## 开发命令

运行测试：

```bash
pytest -q
```

局部语法检查：

```bash
python -m compileall src/llm_chat_skill
```

## 目录概览

```text
src/llm_chat_skill/  Python 代码包（src layout）
  api/               FastAPI 路由、生命周期、WebSocket 分发
  core/              runtime/ memory/ intents/ skills/ policy/ subagents/
  agents/            Manager / Learning / Orchestrator / Trainer
  skills/            技能模型、加载、注册、存储
  tools/             工具实现与 ToolHub
  infra/             配置、日志、LLM Provider、db/
  launch.py          启动入口（python -m llm_chat_skill）
frontend/            Vue 3 前端
ui/                  Streamlit / CLI
scripts/             运维与校验脚本（事件生成、棘轮、迁移）
tests/               pytest
docs/                设计文档
```

## 说明

- `README.md` 和 `ARCHITECTURE.md` 已按 2026-07-16 当前实现更新
- `docs/` 下更细的分模块文档仍可继续细化
