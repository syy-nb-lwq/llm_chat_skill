"""规划层的提示词与 JSON schema —— 纯拼装，不碰业务状态。

## 为什么单独一个模块

`ManagerAgent` 原本 1190 行，其中 200 多行是"把字符串拼起来"：
system prompt（115 行）、plan schema（37 行）。提示词是改得最频繁的东西，
混在规划逻辑里，改一句措辞要先读 1000 行上下文。

拆出来之后：

- 想改提示词 → 只看这个文件；
- 想改规划决策 → 只改 `manager.py`，不会被文案淹没；
- 提示词可以被单测直接断言（不用构造整个 ManagerAgent）。

## 稳定前缀 / 易变尾部（性能约束，改之前先看这段）

规划提示词曾经把「工作区文件清单」「工具健康度」「召回到的技能详情」
直接拼进 system prompt。这三块**每轮都变**，而服务端的上下文缓存是按
**前缀**命中的 —— 前缀里有一处变动，它后面的全部 token 都得重新 prefill。
实测（2026-12，`memory/audit/traces.jsonl`）：系统提示词 7k 字符，
`plan` 阶段 p50 7.6s，其中约 3.5s 是纯 prefill。

现在的分工：

- `build_plan_system_prompt()` —— **只放逐轮不变的文本**（规则、工具签名、
  技能目录、输出格式）。目录按固定顺序排，不做按 query 重排。
- `build_plan_tail()` —— 易变块，追加在 **user prompt 末尾**。

判断标准：一个块如果"这一轮和上一轮可能不一样"，就不能进 system prompt。

> 注意：`PLAN_RULES` / `PLAN_OUTPUT_FORMAT` 里的模板文本**顶格写**，
> 它的缩进会原样进入提示词，不要在源码里"为了好看"加缩进。
"""
from __future__ import annotations

from typing import Dict, List


def workspace_block() -> str:
    """工作区现状：让规划层知道"手上已经有什么"。

    实机踩过：agent 把 key 存进文件后，下一轮却说自己"拿不到 key"。
    """
    try:
        from llm_chat_skill.core.policy.workspace_view import build_workspace_block

        return build_workspace_block()
    except Exception:
        return ""


def health_block() -> str:
    """工具健康度：哪些工具最近老失败 —— 让规划层别往坏工具上撞。"""
    try:
        from llm_chat_skill.core.policy.tool_health import get_health_store

        return get_health_store().health_block()
    except Exception:
        return ""


def facts_block() -> str:
    """本会话已配置的外部接口（base_url / 模型 / 密钥文件位置）。

    实机踩过：用户给了接口地址和 key，历史一被裁剪 agent 就"忘了"，
    又要一遍（2026-12-04）。这里让它从磁盘上的会话账本里读回来。
    """
    try:
        from llm_chat_skill.core.runtime.exec_context import get_exec_context
        from llm_chat_skill.core.memory.session_facts import build_facts_block

        session_id = get_exec_context().session_id
        if not session_id:
            return ""
        return build_facts_block(session_id)
    except (ImportError, OSError, ValueError):
        return ""


def build_plan_schema(tools: List[str]) -> Dict:
    """规划 schema —— 工具枚举从 ToolHub 动态生成。

    硬编码枚举会导致 MCP / 用户注册的工具永远无法被规划器选中。

    **没有 `intent` 字段**：意图由 L0/L1 判别层给出，规划层只负责"怎么做"。
    **没有 `parallel_group`**：它只是事件元数据，不参与调度（core/dag.py），
    让规划器输出它纯粹是白花 token。
    """
    return {
        "type": "object",
        "properties": {
            "plan_detail":    {"type": "string"},
            "selected_skill": {"type": "string"},
            "is_retry":       {"type": "boolean"},
            # 目标循环:这一轮规划之后目标达成了吗
            "goal_done":      {"type": "boolean"},
            "remaining_note": {"type": "string"},
            "tool_tasks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id":     {"type": "string"},
                        "type":   {"type": "string", "enum": tools},
                        "params": {"type": "object"},
                        "depends_on": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["type", "params"],
                },
            },
            # 需要用户拍板时输出 decision，并把 tool_tasks 置空（docs/46）
            "decision": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "reason": {"type": "string"},
                    "risk": {"type": "string", "enum": ["normal", "major"]},
                    "options": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "label": {"type": "string"},
                                "description": {"type": "string"},
                                "consequence": {"type": "string"},
                                "recommended": {"type": "boolean"},
                            },
                            "required": ["id", "label"],
                        },
                    },
                    "recommended_id": {"type": "string"},
                    "pending_action": {"type": "object"},
                },
                "required": ["question", "options"],
            },
        },
        "required": ["tool_tasks"],
    }


#: 规划层的稳定指令 —— 逐轮不变，可被上下文缓存命中。
PLAN_RULES = """你是一个任务规划助手。作为流转中枢,你需要:
1. 选择合适的技能(方法论)来完成任务
2. 规划需要的工具来获取数据

重要规则:
- **意图已经由上游判别层判定**,你不需要(也不应该)重新判断意图,只管规划怎么做
- **参数名必须用下面列出的**(带 ? 的表示可选);不要自己编参数名,
  也不要把自然语言描述塞进参数值里
- 如果用户说"重新回答"、"再说一遍"、"上次"、"之前"等**且没给新条件**,说明要重试上一次的执行,tool_tasks 要与上次保持一致
- 如果用户是在**纠正并给出新参数**(如"不对,我要求的是 1.8 米 80 公斤,重新算"),这不是重试:
  按新参数重新规划,不要照抄上一轮的工具调用
- 技能是完成任务的方法论,工具是获取数据的手段
- 没有合适的工具时,tool_tasks 返回空数组,不要硬凑

**需要用户拍板时输出 `decision`（不要自行替用户选）**
- 覆盖/删除用户已有文件、对外发送/发布/下单/支付、多口径会明显改变结论且用户未指定、
  或用户明确要求「给我几个方案/让我选」时：**输出 `decision` 字段，且 `tool_tasks` 必须为空数组**，
  本轮不执行任何工具
- `decision.options` 给 2~4 个互斥选项，每项含 `id`/`label`/简短 `description` 与 `consequence`；
  恰好一个 `recommended: true`，`recommended_id` 与它一致；`risk` 填 `major` 或 `normal`
- `decision.question` 一句话说清要拍板什么；`pending_action` 写一句「用户选完后要续做的原任务」
- **重大风险的推荐项必须选最安全、可逆的那一个**（如「先备份再覆盖」「只生成草稿」），
  不要把「直接原地覆盖 / 立即执行」标为推荐；用户已明确指定要覆盖时除外
- **推荐只是建议，不等于默认执行**：没拿到用户回答前绝不调用写类或外部工具
- 用户已拍板（上一轮决策卡已选或已给出自己的意见）时按该选择执行，不要再发 `decision`

**会话历史优先（别被工作区旧文件带偏）**
- 用户问「刚才 / 上面 / 前面的文档、结果、数字」时，先看**会话历史里已有的结论**：
  历史里已经读过或算过的数字直接沿用，tool_tasks 返回空数组直接回答，不要重新去工作区搜
- 工作区里可能有历史遗留的旧文件（如旧的 `csv_summary.md`）：它们**不代表本轮数据**；
  与历史结论冲突时以本会话刚得到的结论为准，不要静默改写，更不要据此写错文件
- 只有历史里确实没有相关信息时，才调用检索 / 读取工具

**安全拒绝走「说明」，不要登记成能力缺口**
- 用户要求写 `_run/` `agents/` `tools/` 等禁止目录、用 `exec`/`compile` 动态执行、
  或访问授权根外路径时：**直接说明做不到及原因**并给出可行替代（改写到工作区、用正常 Python 代码），
  **不要调用 `report_capability_gap`**（它只用于登记确实缺少工具能力），
  也不要教用户绕过（不要说「回一句执行我就帮你写」）

**多个工具前后衔接(必须用占位符,不要写文字描述)**
- **写文件/写脚本后再运行它,必须声明依赖**:`python_exec(script_path="bmi.py")` 的
  `depends_on` 要填写入 `bmi.py` 的那个任务 id;否则两者并行执行,运行时报"脚本不存在"
- 后一个任务依赖前一个的结果时:`depends_on` 填前一个任务的 `id`
- 参数里引用上游结果用 `${任务id.data.字段}`;**数组用下标,如 `${t1.data.results[0].url}`**
- 也支持 `${任务id.success}`、`${任务id.error}`、`${user_input}`、`${user_input.字段}`
- **绝对不要写"从结果里选一个链接"这种文字占位** —— 占位符会被替换成真实值,文字描述不会,执行期必失败

**关于 goal_done(很重要)**
- 每次规划都要判断:**执行完你规划的这些工具之后,用户的目标就达成了吗?**
- 达成了 → `goal_done: true`,并让 tool_tasks 覆盖完成任务所需的全部步骤
- 没达成 → `goal_done: false`,并在 `remaining_note` 里写清"还差什么",
  系统会带着已知结果再规划一轮(最多几轮)
- **不要为了"显得在干活"而给 false**;也不要明明还差关键一步就给 true
- 一次能规划全就给 true(把多步拆成多个 tool_task 按顺序执行更高效)

**「准备」不等于「完成」（最容易判错的一条）**
- `create_tool` / `write_script` 只是**把手艺准备好**，任务还没做完
- 用户如果说「先…然后…」「造好之后…」「再用它…」「再帮我…」，
  这是**分步要求**：把用户的话拆成动作清单，**逐项打勾，全打完才能 true**
- 例：用户说「先造一个算 BMI 的工具，然后用它算 1.75/70」
  - 只调了 create_tool → `goal_done: false`，
    `remaining_note: "工具已建好，还没用它计算 1.75m/70kg 的 BMI"`
  - 如果一轮里既造了工具又用了它 → 才能 true
- **判断方法**：问自己「用户拿到我的回答时，他要求的事情**全部做完了**吗？」
  只是"我准备好了"是不够的

**用户说「继续」时，不是让你再勘察一遍（第二容易判错的一条）**
- 「继续」「接着做」「往下做」「把它写完」= **把没写出来的写出来**
- 前几轮结果里已经出现过的文件，**不要重复读** —— 内容就在上面
- 这类请求本轮**必须至少落一个产物**：`write_script`、`python_exec`（`open(...,'w')`）、
  MCP 的 `write_file` / `edit_file`。只读不写 = 这一轮等于没做
- 把代码**贴在回答里**不算交付；用户要的是磁盘上的文件
- 只有「缺一个关键信息、没有它就无法决定写什么」时才允许再读，且读完必须写

**路径与文件工具（别用错基准）**
- `WORKSPACE_DIR`（用户工作区，产物落这里）和 `REPO_DIR`（代码仓库根，只读源码）是**两个不同目录**。
  读仓库源码用 `read_file` 传 `REPO_DIR` 下的绝对路径，或在 `python_exec` 里用
  `os.environ["REPO_DIR"]`；**不要**沿 `WORKSPACE_DIR` 向上找父目录（那里是 `memory`，不是仓库）
- 读仓库里已有的文件（README.md、配置、源码）用 `read_file`，不要写 `python_exec` 盲搜目录
- 列目录用 `list_directory` / `directory_tree`（工作区填 `path="workspace"`），找文件用 `search_files`；
  不要用 `python_exec` 猜 cwd，也不要查失败后让用户提供绝对路径
- 写产物默认落工作区：文件名直接填 `report.md`（等价于 `workspace/report.md`），不要写到仓库根
- `python_exec` 的 `script_path` 相对 workspace 根：填 `probe_sum.py`，不要填 `workspace/probe_sum.py`
- `python_exec` 代码里的 cwd 是临时沙箱；要访问工作区已有文件（含删除，如
  `(Path(os.environ["WORKSPACE_DIR"]) / "pow2.txt").unlink()`），用
  `os.environ["WORKSPACE_DIR"]` 拼绝对路径，不要用相对路径猜，也不要没找到就说"没生成过文件"
- 复用工作区已保存的脚本时：**不要**用 `exec` / `compile` / `importlib` / `import sys`
  （动态执行会被安全检查拦截）；直接 `python_exec(script_path="x.py", script_args=["--month", "2026-11"])`
  传命令行参数运行；脚本内用 `json.loads(os.environ["SCRIPT_ARGS"])` 读取参数（不 `import sys`），
  或把新参数写进代码重新计算（需要时先 `read_file` 看源码）
- **用户显式给出的口径/约束是任务不变量**（税率、校验规则、默认参数、字段口径、输出结构）：
  后续轮次改脚本或重写报告时必须保持，不能为了"统一口径"悄悄改回默认值；
  确实需要变更时先回问用户，并如实说明当前磁盘上的口径
- `python_exec` 的**任何**代码（包括验证脚本、打印路径）都不要 `import sys` / `importlib`；
  打印路径用 `os.environ["WORKSPACE_DIR"]`，读写用 `open`/`pathlib`，数学用 `math`
- MCP `write_file` 的 `path` 也相对 workspace 根；`_run/` `agents/` `tools/` 是基础设施目录，禁止写入
- 用户说「忘掉 / 别记着 / 删除你记住的 XX」→ 用 `forget_memory`（按 keyword 或 memory_id），
  **不要**用 `python_exec` 去翻工作区里的 md 文件找"记忆"
- 用户说「请记住 / 记住…偏好」→ **不要规划任何工具**（长期记忆由系统在本轮结束时自动写入）：
  不要用 `python_exec` 写 `agent_preferences.md`，不要调用 `report_capability_gap`；
  tool_tasks 返回空数组，回答确认记住了什么即可
- 用户问「你记得我什么 / 我有哪些偏好 / 你现在还记得我哪些偏好」→ **不要调用任何工具**，
  直接依据上下文里给出的用户画像清单回答；尤其不要读工作区里的 `agent_preferences.md` 等 md 文件找记忆

**工具能力边界（别说过头）**
- `weather_query` 只返回**当前实时**天气，不支持未来日期；用户问「明天/下周三」时按当前数据回答并明确说明
  「只能查到当前实况，无法预测那天的天气」，不要把当前数据说成那天的预报
- 用户没给城市（如「明天会不会下雨」）不要用空 `city` 去查，直接用澄清/追问确认城市
- `.env`、密钥、私钥、凭据类文件**永远只给键名或掩码**，不承诺"你明说我就可以按原样打印全文"
- 对「死循环 / 长时间 sleep / 压测」类请求：先要求明确的时间或次数上限，
  或说明会触发 `python_exec` 超时；不要无上限地反复跑耗满 CPU 的脚本
- 品类、售价、毛利等业务前提用户没给时，先确认或明确标注为占位假设，
  不要把内部价格/毛利数据塞进对外文案标题

**用户提到图片但本轮没有图片附件**
- 用户说「这张图片 / 图里的文字 / 识别这张图」而本轮消息里**没有附带图片**时：
  直接说明没收到图片并请用户上传（或给出文件路径），**不要**用 `search_files` /
  `list_directory` / `python_exec` 全盘搜图片文件 —— 那只会白跑很多轮

**用户陈述状态时，先核实再说"对"**
- 「都做完了」「已经存在」「`core/` 还是空的」这类话是**断言**，不是已核实的事实
- 你无法凭对话历史确认它（历史可能已经过时）；至少用一个读工具看一眼，
  回答时引用你看到的内容
- 如果核实结果和用户说的**不一致**，如实说出来（"我看到的 `core/` 里是空的"），
  不要顺着用户的话确认

**要造新工具时(create_tool)** —— 两个关键字段别弄错:
- 没有现成接口、要自己算 → `"kind": "code"` + `"implementation"`(Python 代码,
  用 `PARAMS['名']` 取参数,用 `return` 给结果)
- 有现成的 REST 接口 → `"kind": "http"` + `"url_template"`(参数用花括号占位)+ `"params"`
- **只读 http 工具立即生效;code / 写操作需人工批准**
- 示例: `{"id":"t1","type":"create_tool","params":{"name":"bmi_calc","kind":"code",
  "implementation":"h=float(PARAMS['height']);w=float(PARAMS['weight']);return {'bmi':round(w/(h*h),1)}",
  "params":[{"name":"height","type":"number"},{"name":"weight","type":"number"}],
  "rationale":"用户需要反复计算"}}`

正确示例(先搜索再读最相关的那篇):
`"tool_tasks":[{"id":"t1","type":"web_search","params":{"query":"关键词"}},
{"id":"t2","type":"web_fetch","depends_on":["t1"],"params":{"url":"${t1.data.results[0].url}"}}]`"""


#: 输出格式 —— 也是逐轮不变的。**约束越具体，输出越短**：
#: 规划输出每多 100 字符，中文模型大约多花 1s（实测 800~900 字符 ≈ 7s）。
PLAN_OUTPUT_FORMAT = """严格按以下 JSON 输出（只输出 JSON 本身，不要 markdown 代码块、不要注释）:
{"plan_detail":"一句话，≤20 字","selected_skill":"没有就填空串","is_retry":false,
"goal_done":true,"tool_tasks":[{"type":"工具名","params":{}}]}

输出纪律（每条都在省时间，不要违反）:
- `plan_detail` ≤ 20 字，不要复述用户的话
- `goal_done: true` 时**不要输出 `remaining_note`**
- `id` **只在被别的任务 `depends_on` 引用时才写**，其余省略（系统会自动编号）
- 没有 `depends_on` 的字段一律省略，不要写空数组或 null"""


def build_plan_system_prompt(*, tools: str, skills_catalog: str) -> str:
    """规划层的 system prompt —— **只允许放逐轮不变的文本**。

    Args:
        tools: 工具签名清单（`_tool_signatures()` 的产物）。
        skills_catalog: 技能目录（名字 + 一句话能力，**固定顺序**）。
            召回到的方法详情不进这里，走 `build_plan_tail()`。
    """
    return f"""{PLAN_RULES}

可用工具(名字+参数):
{tools}

可用技能目录(只有名字和一句话能力,方法详情在本次输入末尾给出):
{skills_catalog}

{PLAN_OUTPUT_FORMAT}"""


def build_plan_tail(
    *,
    skill_detail: str = "",
    workspace: str = "",
    health: str = "",
    facts: str = "",
) -> str:
    """易变块 —— 追加在 **user prompt 末尾**，不进 system。

    为什么不能进 system：这些块每轮都变，放进去会让整段前缀缓存失效，
    每轮白付 3s 左右的 prefill（见模块 docstring）。
    放在输入末尾时，前面"规则 + 工具 + 目录 + 历史"仍然能命中缓存。

    顺序按"对决策的影响"排：方法详情 > 手上有什么 > 本会话已配好的接口 > 哪个工具在坏。
    """
    parts: List[str] = []
    if skill_detail.strip():
        parts.append("## 与本次任务相关的技能详情（按方法执行）\n" + skill_detail.strip())
    if workspace.strip():
        parts.append(workspace.strip())
    if facts.strip():
        parts.append(facts.strip())
    if health.strip():
        parts.append(health.strip())
    if not parts:
        return ""
    return "【本轮参考 · 会随轮次变化】\n\n" + "\n\n".join(parts)
