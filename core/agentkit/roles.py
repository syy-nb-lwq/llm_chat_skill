"""角色画像 —— 一个岗位是什么，以及它被授权做什么。

## 核心思想：角色不是提示词，是**配置**

常见做法是给每个角色写一段人设提示词，靠"提示模型请不要做 X"来约束。
本项目不这么做：**角色画像直接决定工具表、技能集、记忆范围、预算**，
运行时按画像**裁剪工具**（未授权的工具**不出现在 schema 里**）。

为什么：提示词约束是**软的** —— 模型会照做但不保证；而"工具根本不在表里"
是**硬的** —— 它想做也做不到。

## 能力模型（docs/18 §3）

十项能力，分四组。角色在每项能力上是"主责 / 受限 / 不做"三态：

- 认知：目标解析、情境装配、计划分解
- 执行：资源获取、执行与自检、恢复
- 协同：沟通、交接
- 自我约束：预算管理、升级与求助

`ROLE_CAPABILITY_MATRIX` 把这张表固化成代码，
`RoleProfile.validate()` 会检查角色声明的能力项是否合法。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# ===== 能力项 =====

CAP_GOAL_PARSE = "goal_parse"
CAP_CONTEXT_ASSEMBLE = "context_assemble"
CAP_PLAN_DECOMPOSE = "plan_decompose"
CAP_RESOURCE_ACQUIRE = "resource_acquire"
CAP_EXECUTE_SELFCHECK = "execute_selfcheck"
CAP_RECOVER = "recover"
CAP_COMMUNICATE = "communicate"
CAP_HANDOFF = "handoff"
CAP_BUDGET = "budget"
CAP_ESCALATE = "escalate"
#: 委派：把任务拆出去交给人做，并为结果负责（docs/29 §3.1）
#:
#: 为什么单开一项而不复用 `PLAN_DECOMPOSE`：**拆得开 ≠ 有资格派**。
#: reviewer 能把"为什么不合格"拆成三条意见，但它绝不该有派活权
#: —— 否则它会让别人替它改代码。
CAP_DELEGATE = "delegate"

#: 全部合法能力项
CAPABILITIES: Tuple[str, ...] = (
    CAP_GOAL_PARSE,
    CAP_CONTEXT_ASSEMBLE,
    CAP_PLAN_DECOMPOSE,
    CAP_RESOURCE_ACQUIRE,
    CAP_EXECUTE_SELFCHECK,
    CAP_RECOVER,
    CAP_COMMUNICATE,
    CAP_HANDOFF,
    CAP_DELEGATE,
    CAP_BUDGET,
    CAP_ESCALATE,
)

#: 委派树里一个节点的三种形态（docs/29 §3.2）
KIND_PLANNER = "planner"     # 只拆不干
KIND_HYBRID = "hybrid"       # 能拆能干
KIND_WORKER = "worker"       # 只干

#: 合法作用域
MEMORY_SCOPES: Tuple[str, ...] = ("agent", "session", "user", "global")

#: 合法副作用级别
SIDE_EFFECT_READ = "read"
SIDE_EFFECT_WRITE = "write"
SIDE_EFFECT_NET = "net"
SIDE_EFFECT_EXEC = "exec"
SIDE_EFFECT_MONEY = "money"
SIDE_EFFECTS: Tuple[str, ...] = (
    SIDE_EFFECT_READ,
    SIDE_EFFECT_WRITE,
    SIDE_EFFECT_NET,
    SIDE_EFFECT_EXEC,
    SIDE_EFFECT_MONEY,
)


class Capability:
    """能力项常量集合（用类属性便于 `Capability.PLAN_DECOMPOSE` 这样引用）。"""

    GOAL_PARSE = CAP_GOAL_PARSE
    CONTEXT_ASSEMBLE = CAP_CONTEXT_ASSEMBLE
    PLAN_DECOMPOSE = CAP_PLAN_DECOMPOSE
    RESOURCE_ACQUIRE = CAP_RESOURCE_ACQUIRE
    EXECUTE_SELFCHECK = CAP_EXECUTE_SELFCHECK
    RECOVER = CAP_RECOVER
    COMMUNICATE = CAP_COMMUNICATE
    HANDOFF = CAP_HANDOFF
    DELEGATE = CAP_DELEGATE
    BUDGET = CAP_BUDGET
    ESCALATE = CAP_ESCALATE

    ALL = CAPABILITIES


# ===== 授权与预算 =====


@dataclass
class ToolGrant:
    """工具授权。

    `allow` 是**白名单** —— 不在表里的工具**不出现在这个角色的 schema 里**。
    `allow_all=True` 表示"不裁剪"（通才角色），此时 `allow` 只作说明用。
    """

    allow: List[str] = field(default_factory=list)
    deny: List[str] = field(default_factory=list)
    side_effect: str = SIDE_EFFECT_READ
    max_calls: int = 0          # 0 = 不限（仍受父预算约束）
    #: 不裁剪（= 全部已注册工具）。与"白名单为空"不同 —— 这是显式声明。
    allow_all: bool = False

    def allows(self, name: str) -> bool:
        if name in self.deny:
            return False
        if self.allow_all:
            return True
        return name in self.allow

    def validate(self) -> List[str]:
        problems: List[str] = []
        if not self.allow and not self.allow_all:
            problems.append("tools.allow 不能为空（没有工具的角色等于没有岗位）")
        if len(set(self.allow)) != len(self.allow):
            problems.append("tools.allow 里有重复项")
        if self.side_effect not in SIDE_EFFECTS:
            problems.append(
                f"tools.side_effect 非法: {self.side_effect}"
                f"（允许: {', '.join(SIDE_EFFECTS)}）"
            )
        if self.max_calls < 0:
            problems.append("tools.max_calls 不能为负")
        overlap = set(self.allow) & set(self.deny)
        if overlap:
            problems.append(f"工具同时在 allow 和 deny 里: {', '.join(sorted(overlap))}")
        return problems

    def to_dict(self) -> Dict:
        return {
            "allow": list(self.allow),
            "deny": list(self.deny),
            "side_effect": self.side_effect,
            "max_calls": self.max_calls,
            "allow_all": self.allow_all,
        }


@dataclass(init=False)
class Budget:
    """预算。父子继承：**子预算每一维都不得超过父预算**。

    计量单位是 **step（步）**，不是「轮」（docs/28 §2 / §3.1）：

    - `max_steps` = LLM 调用数 + 工具执行数，是主闸门；
    - `max_cycles_fuse` **不是预算**，只防"模型疯了/代码死循环"，
      撞到必须记 `fuse_tripped` 并告警，不能当成正常收尾；
    - `max_rounds` 是旧名，构造时仍接受（映射到 `max_steps`），
      读请用 `max_steps`。
    """

    max_steps: int = 30
    max_seconds: int = 300
    max_tool_calls: int = 20
    max_messages: int = 8
    max_context_chars: int = 12000
    max_tokens: int = 0          # 0 = 不限
    # 细分维度（0 = 不限）：只限工具步 / 只限 LLM 步
    max_tool_steps: int = 0
    max_llm_steps: int = 0
    # 熔断：正常路径永远碰不到
    max_cycles_fuse: int = 30

    def __init__(
        self,
        *,
        max_steps: Optional[int] = None,
        max_seconds: int = 300,
        max_tool_calls: int = 20,
        max_messages: int = 8,
        max_context_chars: int = 12000,
        max_tokens: int = 0,
        max_tool_steps: int = 0,
        max_llm_steps: int = 0,
        max_cycles_fuse: int = 30,
        max_rounds: Optional[int] = None,
    ) -> None:
        # 旧名兼容（docs/28 §2 命名迁移）：`max_rounds` 当步数用。
        # 旧语义是"轮"，一轮通常含 1 次规划 + 若干工具步，所以这里不做换算 ——
        # 换算系数没有依据，宁可让调用方看到真实生效的值。
        if max_steps is None:
            max_steps = max_rounds if max_rounds is not None else 30
        self.max_steps = int(max_steps)
        self.max_seconds = int(max_seconds)
        self.max_tool_calls = int(max_tool_calls)
        self.max_messages = int(max_messages)
        self.max_context_chars = int(max_context_chars)
        self.max_tokens = int(max_tokens or 0)
        self.max_tool_steps = int(max_tool_steps or 0)
        self.max_llm_steps = int(max_llm_steps or 0)
        self.max_cycles_fuse = int(max_cycles_fuse or 30)

    @property
    def max_rounds(self) -> int:
        """已废弃的旧名，只读。等价于 `max_steps`。"""
        return self.max_steps

    def fits_within(self, parent: "Budget") -> Tuple[bool, str]:
        """是否在父预算之内。返回 `(是否合法, 原因)`。

        `max_tokens == 0` 视为不限 —— 0 不参与比较。
        """
        checks = (
            ("max_steps", self.max_steps, parent.max_steps),
            ("max_seconds", self.max_seconds, parent.max_seconds),
            ("max_tool_calls", self.max_tool_calls, parent.max_tool_calls),
            ("max_messages", self.max_messages, parent.max_messages),
            ("max_context_chars", self.max_context_chars, parent.max_context_chars),
        )
        for name, mine, theirs in checks:
            if mine > theirs:
                return False, f"预算超父：{name}={mine} > 父预算 {theirs}"
        if self.max_tokens and parent.max_tokens and self.max_tokens > parent.max_tokens:
            return False, f"预算超父：max_tokens={self.max_tokens} > 父预算 {parent.max_tokens}"
        return True, ""

    def to_dict(self) -> Dict:
        return {
            "max_steps": self.max_steps,
            "max_seconds": self.max_seconds,
            "max_tool_calls": self.max_tool_calls,
            "max_messages": self.max_messages,
            "max_context_chars": self.max_context_chars,
            "max_tokens": self.max_tokens,
            "max_tool_steps": self.max_tool_steps,
            "max_llm_steps": self.max_llm_steps,
            "max_cycles_fuse": self.max_cycles_fuse,
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict]) -> "Budget":
        """反向构造（F6-4 快照恢复用）。缺键走字段默认值，不硬下标。

        认旧键 `max_rounds`（老快照）—— 否则恢复出来会静默变成默认 30 步。
        """
        if not isinstance(data, dict):
            return cls()
        allowed = {f for f in cls.__dataclass_fields__} | {"max_rounds"}
        return cls(**{k: v for k, v in data.items() if k in allowed})


# ===== 角色画像 =====


@dataclass
class RoleProfile:
    """一个岗位的完整画像。"""

    role_id: str
    title: str = ""
    purpose: str = ""
    capabilities: List[str] = field(default_factory=list)
    tools: ToolGrant = field(default_factory=ToolGrant)
    skills: List[str] = field(default_factory=list)
    memory_scopes: List[str] = field(default_factory=lambda: ["agent", "session"])
    #: 工位目录 —— **相对 `memory/workspace/`**，不是相对仓库根。
    #:
    #: 早期写成 `workspace/generalist`，读起来像"仓库下的 workspace/"。虽然当时
    #: 没有代码去 mkdir 它，但这个值一旦被下一个接入方照着用，就会在仓库根造出
    #: 第二套 `workspace/`，和 `memory/workspace/` 并存 —— 用户的代码目录被污染，
    #: 而且下载口只认后者，产物会"生成了但看不见"。
    #: 现在统一成 `agents/<role>`，与 `memory/workspace/` 下的真实布局对齐。
    workspace: str = ""
    budget: Budget = field(default_factory=Budget)
    report_schema: str = "report.v1"
    escalate_when: List[str] = field(default_factory=list)
    #: 验收标准模板：子任务没写 acceptance_criteria 时继承（docs/25 §3.2 / 决策 #2）
    acceptance_template: List[str] = field(default_factory=list)

    # ===== 委派授权（docs/29 §3.2）=====
    #: 允许派给哪些角色（空 = 不能派）。**硬白名单**：越权在建图期整批拒绝。
    child_roles: List[str] = field(default_factory=list)
    #: 单次最多派几个（0 = 不限，仍受 DelegationPolicy.max_fanout 约束）
    max_children: int = 0
    #: 可划给子树的步数占比（0.0 ~ 1.0）。0 = 不派。
    #:
    #: 这不是"建议值"：`Budget` 的 max_steps 是**含子树**的总额，
    #: 所以协调者划出去 0.8，自己只剩 0.2 步做规划与汇总 —— 逼着它别退化成通才。
    subtree_ratio: float = 0.0

    @property
    def can_delegate(self) -> bool:
        """能不能派活 = 有能力项 + 有子角色白名单 + 有子树额度。三者缺一不可。

        这是**授权判定**，不是建议。`core/subagents.py` 用它决定
        `run_subagents` 是否进工具表 —— worker 想派也派不了（docs/29 §3.4）。
        """
        return (
            CAP_DELEGATE in self.capabilities
            and bool(self.child_roles)
            and self.subtree_ratio > 0
        )

    @property
    def kind(self) -> str:
        """`planner`（只拆不干）/ `hybrid`（能拆能干）/ `worker`（只干）。

        判据是"能不能自己动手"：没有 `execute_selfcheck` 说明它没有执行工具，
        只负责拆分与监督。这比另开一个 `kind` 字段更省事 ——
        少一个字段就少一处"字段和能力打架"的可能。
        """
        if not self.can_delegate:
            return KIND_WORKER
        return KIND_PLANNER if CAP_EXECUTE_SELFCHECK not in self.capabilities else KIND_HYBRID

    def validate(self) -> List[str]:
        """返回问题列表（空 = 合法）。不抛异常 —— 调用方要一次性看到所有问题。"""
        problems: List[str] = []
        if not self.role_id or not self.role_id.strip():
            problems.append("role_id 不能为空")
        if not self.capabilities:
            problems.append("capabilities 至少要有 1 项")
        unknown = [c for c in self.capabilities if c not in CAPABILITIES]
        if unknown:
            problems.append(f"未知能力项: {', '.join(unknown)}")
        problems.extend(self.tools.validate())
        for skill in self.skills:
            if "@" not in skill or not skill.split("@", 1)[1].strip():
                problems.append(f"技能引用格式应为 name@version: {skill}")
        bad_scope = [s for s in self.memory_scopes if s not in MEMORY_SCOPES]
        if bad_scope:
            problems.append(
                f"非法记忆作用域: {', '.join(bad_scope)}"
                f"（允许: {', '.join(MEMORY_SCOPES)}）"
            )
        if not self.memory_scopes:
            problems.append("memory_scopes 不能为空")
        if not self.workspace:
            problems.append("workspace 不能为空（子智能体要有自己的工位）")

        # ===== 委派授权（docs/29 §3.2）=====
        if self.role_id in self.child_roles:
            problems.append("child_roles 不能包含自己（会无限递归）")
        if any(not str(c or "").strip() for c in self.child_roles):
            problems.append("child_roles 里有空字符串")
        if CAP_DELEGATE in self.capabilities:
            if not self.child_roles:
                problems.append("有 delegate 能力但 child_roles 为空（派不出去）")
        # 这三个只在"能派"时校验：不能派的角色留着 0 值是对的，不该报错
        if self.can_delegate:
            if not (0.0 < float(self.subtree_ratio) <= 0.9):
                problems.append(
                    f"subtree_ratio 必须在 (0, 0.9]，当前 {self.subtree_ratio}"
                    "（要给自己留至少 10% 做规划与汇总）"
                )
            if int(self.max_children) <= 0:
                # 字段语义里 0 = 不限，这对"能派"的角色是个危险的默认值：
                # 一不小心就让协调者一次铺开 10 个孩子。要求显式写明。
                problems.append(
                    "能派的角色必须写明 max_children（单次最多派几个，0 在本字段表示不限）"
                )
            if self.budget.max_steps < 20:
                problems.append(
                    f"能派的角色至少要有 20 步（现在的 {self.budget.max_steps} 步"
                    "不够规划 + 汇总的底价）"
                )
        elif float(self.subtree_ratio) > 0:
            problems.append("不能派的角色不应有 subtree_ratio（会让人误以为它能派）")
        return problems

    def to_dict(self) -> Dict:
        return {
            "role_id": self.role_id,
            "title": self.title,
            "purpose": self.purpose,
            "capabilities": list(self.capabilities),
            "tools": self.tools.to_dict(),
            "skills": list(self.skills),
            "memory_scopes": list(self.memory_scopes),
            "workspace": self.workspace,
            "budget": self.budget.to_dict(),
            "report_schema": self.report_schema,
            "escalate_when": list(self.escalate_when),
            "acceptance_template": list(self.acceptance_template),
            "child_roles": list(self.child_roles),
            "max_children": self.max_children,
            "subtree_ratio": self.subtree_ratio,
        }

    def as_prompt(self) -> str:
        """给 LLM 看的一句角色说明（**只是说明，不是授权**）。"""
        caps = "、".join(self.capabilities)
        return (
            f"{self.title or self.role_id}：{self.purpose}\n"
            f"  能力: {caps}\n"
            f"  可用工具: {', '.join(self.tools.allow) or '（无）'}\n"
            f"  记忆范围: {', '.join(self.memory_scopes)}"
        )


class RoleRegistry:
    """角色模板注册表。"""

    def __init__(self, roles: Optional[List[RoleProfile]] = None):
        self._roles: Dict[str, RoleProfile] = {}
        for role in roles or []:
            self.register(role)

    def register(self, profile: RoleProfile) -> None:
        if profile.role_id in self._roles:
            raise ValueError(f"角色已存在: {profile.role_id}")
        self._roles[profile.role_id] = profile

    def get(self, role_id: str) -> Optional[RoleProfile]:
        return self._roles.get(role_id)

    def names(self) -> List[str]:
        return list(self._roles.keys())

    def all(self) -> List[RoleProfile]:
        return list(self._roles.values())

    def as_prompts(self) -> Dict[str, str]:
        return {rid: p.as_prompt() for rid, p in self._roles.items()}

    def validate_all(self) -> List[str]:
        """整表校验：逐个 `validate()` + 交叉引用检查（docs/29 §3.2）。

        `child_roles` 的存在性只能在**有注册表**的地方判 ——
        单个 `RoleProfile.validate()` 看不到别人，所以拆成两层：
        字段格式归角色自己，引用完整性归注册表。
        """
        problems: List[str] = []
        for role in self._roles.values():
            problems.extend(f"{role.role_id}: {p}" for p in role.validate())
        for role in self._roles.values():
            for child in role.child_roles:
                if child not in self._roles:
                    problems.append(
                        f"{role.role_id}: child_roles 引用了不存在的角色 {child}"
                    )
        return problems


# ===== 预置角色 =====


def default_roles() -> List[RoleProfile]:
    """起步角色。

    **不要一次写十个** —— 角色多了以后没人记得住谁干什么，
    编排质量反而下降。先把这几个用顺，再按真实任务加。

    `generalist` 是**兜底角色**：工具白名单在运行时按当前已注册工具动态填充，
    所以它等价于"什么都能干，但仍然是受约束的岗位"（有预算、有工位、
    有上下文预算）。主智能体给子任务指定了别的角色，就按别的角色裁。

    三个形态（docs/29 §3.2）：`planner` 只拆不干（coordinator）、
    `hybrid` 能拆能干（generalist）、`worker` 只干（其余四个）。

    下面四个 worker **刻意不写** `child_roles` / `subtree_ratio`：
    它们没有 `delegate` 能力，`can_delegate` 恒为 False，写不写都派不出去。
    少两个字段就少一处"字段和能力打架"的可能 —— 真要哪天给某个 worker
    加上派活权，`validate()` 会立刻要求它补齐这三样，不会静默半残。
    """
    return [
        RoleProfile(
            role_id="generalist",
            title="通才",
            purpose="没有更合适的岗位时的默认执行者；活太大时也能自己派人",
            capabilities=[
                Capability.GOAL_PARSE,
                Capability.CONTEXT_ASSEMBLE,
                Capability.PLAN_DECOMPOSE,
                Capability.RESOURCE_ACQUIRE,
                Capability.EXECUTE_SELFCHECK,
                Capability.RECOVER,
                Capability.COMMUNICATE,
                Capability.HANDOFF,
                Capability.DELEGATE,
                Capability.BUDGET,
                Capability.ESCALATE,
            ],
            tools=ToolGrant(allow=[], allow_all=True, side_effect=SIDE_EFFECT_EXEC),
            memory_scopes=["agent", "session", "user"],
            workspace="agents/generalist",
            budget=Budget(max_steps=30, max_seconds=420, max_tool_calls=25),
            report_schema="report.v1",
            acceptance_template=[
                "产出非空结论",
                "结论中不含明显的执行失败信息",
            ],
            # hybrid：能自己干，也能派（docs/29 §3.3）
            child_roles=["researcher", "implementer", "reviewer"],
            max_children=3,
            subtree_ratio=0.5,
        ),
        RoleProfile(
            role_id="coordinator",
            title="协调者",
            purpose="把一块复杂工作拆给专职的人做，自己负责分工、卡点与汇总",
            capabilities=[
                Capability.GOAL_PARSE,
                Capability.CONTEXT_ASSEMBLE,
                Capability.PLAN_DECOMPOSE,
                Capability.DELEGATE,
                Capability.COMMUNICATE,
                Capability.HANDOFF,
                Capability.BUDGET,
                Capability.ESCALATE,
            ],
            # 注意：**没有** EXECUTE_SELFCHECK / RESOURCE_ACQUIRE。
            # 这不是"建议它别干"——它的工具表里根本不会有写文件、跑脚本的工具。
            tools=ToolGrant(
                allow=[
                    "run_subagents", "subagent_status",
                    "read_file", "read_document",
                ],
                side_effect=SIDE_EFFECT_READ,
            ),
            memory_scopes=["agent", "session"],
            workspace="agents/coordinator",
            budget=Budget(max_steps=40, max_seconds=600, max_tool_calls=20),
            report_schema="report.v1",
            escalate_when=["下级全部失败", "子树额度不足", "任务边界不清"],
            acceptance_template=[
                "列出每个子任务的结果与状态（含失败项）",
                "失败项必须说明原因，不得合并成「已完成」",
                "合计结论要能追溯到具体子任务",
            ],
            child_roles=["researcher", "implementer", "reviewer", "reporter"],
            max_children=4,
            # 40 步里最多 32 步分给孩子，自己留 8 步做规划 + 汇总
            subtree_ratio=0.8,
        ),
        RoleProfile(
            role_id="researcher",
            title="研究员",
            purpose="检索与取证，产出带来源的事实清单",
            capabilities=[
                Capability.GOAL_PARSE,
                Capability.CONTEXT_ASSEMBLE,
                Capability.RESOURCE_ACQUIRE,
                Capability.COMMUNICATE,
                Capability.HANDOFF,
                Capability.BUDGET,
                Capability.ESCALATE,
            ],
            tools=ToolGrant(
                allow=["web_search", "web_fetch", "read_file", "read_document"],
                side_effect=SIDE_EFFECT_READ,
            ),
            memory_scopes=["agent", "session", "user"],
            workspace="agents/researcher",
            # worker：**显式**声明"不派活"。留默认值也能跑，但显式写出来，
            # 后续谁想给 worker 加派活权，validate() 会立刻要求它补齐三样，
            # 不会出现"有 delegate 能力、但没有 child_roles"的静默半残。
            child_roles=[],
            subtree_ratio=0.0,
            budget=Budget(max_steps=25, max_seconds=300, max_tool_calls=20),
            report_schema="report.v1",
            escalate_when=["搜索不到关键信息", "来源互相矛盾"],
            acceptance_template=[
                "每条结论带来源链接",
                "区分事实与推断",
                "列出未查到的部分",
            ],
        ),
        RoleProfile(
            role_id="implementer",
            title="实现工程师",
            purpose="写代码、造工具、跑通验证，产出可运行的东西",
            capabilities=[
                Capability.GOAL_PARSE,
                Capability.CONTEXT_ASSEMBLE,
                Capability.RESOURCE_ACQUIRE,
                Capability.EXECUTE_SELFCHECK,
                Capability.RECOVER,
                Capability.COMMUNICATE,
                Capability.HANDOFF,
                Capability.BUDGET,
                Capability.ESCALATE,
            ],
            tools=ToolGrant(
                allow=[
                    "python_exec", "write_script", "create_tool",
                    "read_file", "read_document",
                ],
                side_effect=SIDE_EFFECT_EXEC,
            ),
            memory_scopes=["agent", "session"],
            workspace="agents/implementer",
            # worker：显式声明不派活（见 researcher 处说明）
            child_roles=[],
            subtree_ratio=0.0,
            budget=Budget(max_steps=60, max_seconds=600, max_tool_calls=30),
            report_schema="report.v1",
            escalate_when=["需要高风险权限", "连续两轮跑不通"],
            acceptance_template=[
                "代码语法可执行",
                "给出运行结果",
                "说明副作用与依赖",
            ],
        ),
        RoleProfile(
            role_id="reviewer",
            title="审查员",
            purpose="只读地检查交付物是否满足验收标准",
            capabilities=[
                Capability.CONTEXT_ASSEMBLE,
                Capability.RESOURCE_ACQUIRE,
                Capability.EXECUTE_SELFCHECK,
                Capability.COMMUNICATE,
                Capability.HANDOFF,
                Capability.BUDGET,
                Capability.ESCALATE,
            ],
            tools=ToolGrant(
                allow=["read_file", "read_document", "video_probe"],
                side_effect=SIDE_EFFECT_READ,
            ),
            memory_scopes=["agent", "session"],
            workspace="agents/reviewer",
            # worker：显式声明不派活（见 researcher 处说明）
            child_roles=[],
            subtree_ratio=0.0,
            budget=Budget(max_steps=15, max_seconds=180, max_tool_calls=10),
            report_schema="report.v1",
            escalate_when=["发现交付物与验收标准不符"],
            acceptance_template=[
                "逐条对照验收标准给出通过/不通过",
                "不通过项指出具体问题",
                "不修改被审查的交付物",
            ],
        ),
        RoleProfile(
            role_id="reporter",
            title="汇报员",
            purpose="把结论整理成用户可读的材料",
            capabilities=[
                Capability.CONTEXT_ASSEMBLE,
                Capability.COMMUNICATE,
                Capability.HANDOFF,
                Capability.BUDGET,
            ],
            tools=ToolGrant(
                allow=["read_file", "read_document"],
                side_effect=SIDE_EFFECT_READ,
            ),
            memory_scopes=["agent", "session", "user"],
            workspace="agents/reporter",
            # worker：显式声明不派活（见 researcher 处说明）
            child_roles=[],
            subtree_ratio=0.0,
            budget=Budget(max_steps=10, max_seconds=120, max_tool_calls=12),
            report_schema="report.v1",
        ),
    ]


#: 能力 × 角色 授权矩阵（docs/18 §3.2）
#:
#: `●` 主责 ／ `◐` 受限 ／ `—` 不做
ROLE_CAPABILITY_MATRIX: Dict[str, Dict[str, str]] = {
    "main": {
        Capability.GOAL_PARSE: "●",
        Capability.CONTEXT_ASSEMBLE: "●",
        Capability.PLAN_DECOMPOSE: "●",
        Capability.RESOURCE_ACQUIRE: "—",
        Capability.EXECUTE_SELFCHECK: "—",
        Capability.RECOVER: "◐",
        Capability.COMMUNICATE: "●",
        Capability.HANDOFF: "●",
        Capability.DELEGATE: "●",
        Capability.BUDGET: "●",
        Capability.ESCALATE: "●",
    },
    "coordinator": {
        Capability.GOAL_PARSE: "●",
        Capability.CONTEXT_ASSEMBLE: "◐",
        Capability.PLAN_DECOMPOSE: "●",
        Capability.RESOURCE_ACQUIRE: "—",
        Capability.EXECUTE_SELFCHECK: "—",
        Capability.RECOVER: "◐",
        Capability.COMMUNICATE: "●",
        Capability.HANDOFF: "●",
        Capability.DELEGATE: "●",
        Capability.BUDGET: "●",
        Capability.ESCALATE: "●",
    },
    "researcher": {
        Capability.GOAL_PARSE: "◐",
        Capability.CONTEXT_ASSEMBLE: "◐",
        Capability.PLAN_DECOMPOSE: "—",
        Capability.RESOURCE_ACQUIRE: "●",
        Capability.EXECUTE_SELFCHECK: "●",
        Capability.RECOVER: "●",
        Capability.COMMUNICATE: "◐",
        Capability.HANDOFF: "●",
        Capability.DELEGATE: "—",
        Capability.BUDGET: "◐",
        Capability.ESCALATE: "●",
    },
    "implementer": {
        Capability.GOAL_PARSE: "◐",
        Capability.CONTEXT_ASSEMBLE: "◐",
        Capability.PLAN_DECOMPOSE: "—",
        Capability.RESOURCE_ACQUIRE: "●",
        Capability.EXECUTE_SELFCHECK: "●",
        Capability.RECOVER: "●",
        Capability.COMMUNICATE: "◐",
        Capability.HANDOFF: "●",
        Capability.DELEGATE: "—",
        Capability.BUDGET: "◐",
        Capability.ESCALATE: "●",
    },
    "reviewer": {
        Capability.GOAL_PARSE: "—",
        Capability.CONTEXT_ASSEMBLE: "◐",
        Capability.PLAN_DECOMPOSE: "—",
        Capability.RESOURCE_ACQUIRE: "◐",
        Capability.EXECUTE_SELFCHECK: "●",
        Capability.RECOVER: "◐",
        Capability.COMMUNICATE: "◐",
        Capability.HANDOFF: "●",
        Capability.DELEGATE: "—",
        Capability.BUDGET: "◐",
        Capability.ESCALATE: "●",
    },
    "reporter": {
        Capability.GOAL_PARSE: "—",
        Capability.CONTEXT_ASSEMBLE: "◐",
        Capability.PLAN_DECOMPOSE: "—",
        Capability.RESOURCE_ACQUIRE: "—",
        Capability.EXECUTE_SELFCHECK: "—",
        Capability.RECOVER: "—",
        Capability.COMMUNICATE: "●",
        Capability.HANDOFF: "●",
        Capability.DELEGATE: "—",
        Capability.BUDGET: "◐",
        Capability.ESCALATE: "◐",
    },
}
