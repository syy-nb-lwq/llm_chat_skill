"""委派判据（docs/29 §4 / §12 测试点 10~15）。

判据的价值一半在"该拆时拆"，另一半在"**不该拆时不拆**"。
后者更难测，所以用例给得比前者多。
"""
import pytest

from llm_chat_skill.core.subagents.agentkit.roles import RoleRegistry, default_roles
from llm_chat_skill.core.runtime.delegation import (
    KIND_NONE,
    KIND_PARALLEL,
    KIND_SPECIALIST,
    KIND_SUPERVISE,
    VETO_BUDGET_FLOOR,
    VETO_DEPTH_LIMIT,
    VETO_MARKED_ATOMIC,
    VETO_NO_CAPABILITY,
    VETO_TREE_FULL,
    DelegationPolicy,
    assess,
)


@pytest.fixture()
def roles():
    return RoleRegistry(default_roles())


@pytest.fixture()
def coord(roles):
    return roles.get("coordinator")


def _assess(role, goal="分别查 A、B、C 三份资料，各写一段结论", **kw):
    args = dict(
        goal=goal, role=role, depth=1, max_depth=3,
        remaining_steps=100, tree_nodes=2,
    )
    args.update(kw)
    return assess(**args)


# ============================================================
# 1. 五条硬否决（V1~V5）
# ============================================================

def test_veto_no_capability(roles):
    """worker 哪怕分数再高也派不了 —— 这是授权，不是建议。"""
    d = _assess(roles.get("implementer"), "分别查 A、B、C，各写报告，还要验收")
    assert d.delegate is False
    assert d.vetoed_by == VETO_NO_CAPABILITY
    assert d.kind == KIND_NONE


def test_veto_depth_limit(coord):
    d = _assess(coord, depth=3, max_depth=3)
    assert d.delegate is False
    assert d.vetoed_by == VETO_DEPTH_LIMIT


def test_veto_budget_floor(coord):
    """剩余 20 步 < 每块 15×2 —— 拆开只会让每块都做不完。"""
    d = _assess(coord, remaining_steps=20)
    assert d.delegate is False
    assert d.vetoed_by == VETO_BUDGET_FLOOR
    assert "20" in d.reason


def test_veto_tree_full(coord):
    d = _assess(coord, tree_nodes=12, policy=DelegationPolicy(max_tree_nodes=12))
    assert d.delegate is False
    assert d.vetoed_by == VETO_TREE_FULL


def test_veto_marked_atomic(coord):
    """分数够也不派：上级已经把它标成原子任务了。"""
    d = _assess(coord, facts={"marked_atomic": True})
    assert d.delegate is False
    assert d.vetoed_by == VETO_MARKED_ATOMIC


def test_veto_order_capability_before_budget(roles):
    """同时满足"没授权"和"钱不够"时，报**没授权**。

    顺序有意义：深度只说明"够不够得到"，能力才说明"有没有资格"。
    """
    d = _assess(roles.get("reviewer"), depth=3, remaining_steps=1)
    assert d.vetoed_by == VETO_NO_CAPABILITY


# ============================================================
# 2. 打分：该拆的三种形态
# ============================================================

def test_parallel_items(coord):
    d = _assess(coord, "分别查 A、B、C 三份资料，各写一段结论")
    assert d.delegate is True
    assert d.kind == KIND_PARALLEL
    assert d.score >= 3


def test_specialist_by_capability_kinds(coord):
    """靠"需要两类岗位"得分，但并列项给了明确清单 → 仍是 parallel。

    `kind` 只是给观测看的建议拆法，真正的拆法由规划层定。
    """
    d = _assess(
        coord,
        "查一下现有导出格式的约束，然后实现 CSV 导出",
        facts={"parallel_items": ["查约束", "实现导出"], "capability_kinds": ["检索", "实现"]},
    )
    assert d.delegate is True
    assert d.kind in (KIND_PARALLEL, KIND_SPECIALIST)


def test_supervise_is_a_big_task_not_three_small_ones(coord):
    """"一件大事要有人盯着" → 派协调者出去，而不是 main 直接派三个 worker。

    这是本次改动的关键形态（用户原话："需要委派专门的智能体进行分工监督协作"）。
    """
    d = _assess(coord, "把这个方案的实现从头到尾搞定，我要能直接验收")
    assert d.delegate is True
    assert d.kind == KIND_SUPERVISE


# ============================================================
# 3. 不该拆的情形（这部分最容易漏测）
# ============================================================

def test_serial_chain_not_split(coord):
    """先→再→然后→最后：拆开交接成本比串行做完更高。"""
    d = _assess(coord, "先读配置，再改代码，然后在本地跑一遍，最后写说明")
    assert d.delegate is False
    assert d.score < 0      # 不是"分数刚好不够"，是明确扣成负数


def test_single_small_goal_not_split(coord):
    d = _assess(coord, "算一下这个文件多少行")
    assert d.delegate is False
    assert d.vetoed_by == ""    # 不是被硬否决，是复杂度不足
    assert d.kind == KIND_NONE


def test_simple_lookup_not_split(coord):
    d = _assess(coord, "查一下最新的微短剧监管政策")
    assert d.delegate is False


# ============================================================
# 4. 灰区与 LLM 提议（K3：默认关）
# ============================================================

def test_llm_proposal_ignored_by_default(coord):
    """默认 `llm_hint_enabled=False` + `margin=0`，模型说"该拆"也不加分。"""
    base = _assess(coord, "算一下这个文件多少行")
    hinted = _assess(coord, "算一下这个文件多少行", facts={"llm_proposal": True})
    assert hinted.score == base.score
    assert hinted.delegate is False


def test_llm_proposal_counts_in_gray_zone(coord):
    """开了灰区 + 开了提议，才让分数 +1（但绕不过硬否决）。"""
    policy = DelegationPolicy(llm_hint_enabled=True, score_margin=3)
    goal = "把这几份资料整理成一份报告"      # 分数落在 [0, 3) 的灰区
    plain = _assess(coord, goal, policy=policy)
    hinted = _assess(coord, goal, policy=policy, facts={"llm_proposal": True})
    assert plain.score < policy.score_threshold
    assert hinted.score == plain.score + 1


def test_llm_proposal_cannot_bypass_veto(coord):
    policy = DelegationPolicy(llm_hint_enabled=True, score_margin=5)
    d = _assess(coord, depth=3, max_depth=3, policy=policy, facts={"llm_proposal": True})
    assert d.delegate is False
    assert d.vetoed_by == VETO_DEPTH_LIMIT


# ============================================================
# 5. 边界
# ============================================================

def test_assess_accepts_duck_typed_role():
    """只用三个属性 —— 不隐式依赖 RoleProfile（否则判据不可独立测）。"""
    class FakeBudget:
        max_steps = 30

    class FakeRole:
        role_id = "fake"
        can_delegate = True
        budget = FakeBudget()

    d = assess(
        goal="分别查 A、B、C 三份资料，各写一段结论",
        role=FakeRole(), depth=1, max_depth=3, remaining_steps=100, tree_nodes=0,
    )
    assert d.delegate is True


def test_decision_to_dict_has_all_fields(coord):
    d = _assess(coord)
    data = d.to_dict()
    assert set(data) == {"delegate", "kind", "score", "reason", "vetoed_by"}
    assert isinstance(data["score"], int)


def test_policy_from_config_returns_defaults_without_config():
    """配置读不到时回默认值，不抛异常（干净环境/单测要能跑）。"""
    policy = DelegationPolicy.from_config()
    assert policy.score_threshold >= 1
    assert policy.min_child_steps >= 1
    assert policy.max_fanout >= 1
