"""预算树（docs/29 §6 / §12 测试点 16~19）。

这一期最容易出错的地方是**账算错，误杀正常节点**，所以每个用例都
先用小的量把"预留 / 消耗 / 结算 / 归还"跑一遍，再看边界。
"""
import pytest

from llm_chat_skill.core.runtime.budget_tree import (
    BudgetNode,
    current_budget_node,
    make_root,
    push_budget_node,
    reset_budget_node,
)


def test_reserve_capped_by_remaining_and_ratio():
    """批准额 ≤ 剩余 × 占比，且 ≥ min_child_steps 才批。"""
    root = BudgetNode("root", quota=100)
    assert root.reserve("a", 999, 0.5, min_child_steps=15) == 50
    # 剩余 50，再要一半 25 → 批 25
    assert root.reserve("b", 999, 0.5, min_child_steps=15) == 25


def test_reserve_rejects_below_floor():
    """20 步要一半 = 10 < 15 —— 不批一个必然做不完的额度。"""
    root = BudgetNode("root", quota=20)
    assert root.reserve("a", 999, 0.5, min_child_steps=15) == 0
    # 拒绝后不能留下锁定
    assert root.remaining() == 20


def test_reserve_is_idempotent():
    root = BudgetNode("root", quota=100)
    first = root.reserve("a", 999, 0.5, min_child_steps=15)
    second = root.reserve("a", 999, 0.5, min_child_steps=15)
    assert first == second
    assert root.reserved == first        # 不叠加


def test_consecutive_reserves_cannot_exceed_quota():
    """连着预留两次不能超过总额 —— 否则就是"钱印出来了"。"""
    root = BudgetNode("root", quota=40)
    for child in ("a", "b", "c"):
        granted = root.reserve(child, 999, 1.0, min_child_steps=1)
        if granted:
            root.open_child(child, granted)
    assert root.reserved <= root.quota
    assert root.remaining() >= 0


def test_consume_does_not_climb():
    """消耗**不上溯** —— 上溯会和 reserved 重复计算。"""
    root = BudgetNode("root", quota=40)
    granted = root.reserve("a", 999, 0.5, min_child_steps=15)
    child = root.open_child("a", granted)
    child.consume(10)
    assert child.used == 10
    assert root.used == 0               # 父的账不动（钱还是"锁着"的状态）
    assert root.subtree_used() == 10    # 但总消耗看得到


def test_close_settles_and_returns_unused():
    """结算：锁变实付，余额解冻，父的剩余恢复。"""
    root = BudgetNode("root", quota=40)
    child = root.open_child("a", root.reserve("a", 999, 0.5, min_child_steps=15))
    child.consume(10)
    returned = child.close()
    assert returned == 10                    # 20 批的，用了 10，还 10
    assert root.used == 10                   # 实付进父账
    assert root.reserved == 0                 # 锁释放
    assert root.remaining() == 30             # 40 - 10


def test_returned_budget_can_be_reused():
    """先跑完的节点把余额还回去，后面的还能拿 —— 否则一次保守预留永久占死。"""
    root = BudgetNode("root", quota=40)
    first = root.open_child("a", root.reserve("a", 999, 0.5, min_child_steps=15))
    first.consume(2)
    first.close()
    assert root.remaining() == 38
    later = root.reserve("b", 999, 1.0, min_child_steps=15)
    assert later == 38


def test_close_is_idempotent():
    root = BudgetNode("root", quota=40)
    child = root.open_child("a", 20)
    assert child.close() == 20
    assert child.close() == 0        # 第二次不再加，也不重复结算
    assert root.used == 0


def test_release_frees_a_grant_that_never_opened():
    """批了但没开子（例如中途改变主意），要能撤回，否则额度泄漏。"""
    root = BudgetNode("root", quota=40)
    granted = root.reserve("a", 999, 0.5, min_child_steps=15)
    assert root.remaining() == 20
    assert root.release("a") == granted
    assert root.remaining() == 40


def test_subtree_used_counts_settled_and_running():
    """已结算的在 `used` 里，还在跑的在 children 里 —— 不重复计数。"""
    root = BudgetNode("root", quota=100)
    done = root.open_child("a", root.reserve("a", 999, 0.3, min_child_steps=1))
    done.consume(10)
    done.close()                                   # 结算进 root.used
    running = root.open_child("b", root.reserve("b", 999, 0.3, min_child_steps=1))
    running.consume(7)
    assert root.subtree_used() == 17               # 10 + 7，不是 27


def test_snapshot_shape():
    root = BudgetNode("root", quota=40)
    child = root.open_child("a", root.reserve("a", 999, 0.5, min_child_steps=15))
    child.consume(3)
    snap = root.snapshot()
    assert snap["quota"] == 40
    assert snap["children"]["a"]["used"] == 3
    assert snap["subtree_used"] == 3
    assert root.to_dict()["node_id"] == "root"


def test_contextvar_roundtrip():
    token = push_budget_node(make_root(50, "turn1"))
    try:
        node = current_budget_node()
        assert node is not None and node.quota == 50
    finally:
        reset_budget_node(token)
    assert current_budget_node() is None


def test_reset_with_stale_token_is_ignored():
    """token 被重复 reset 不该炸 —— 记账失败不能中断任务。"""
    token = push_budget_node(make_root(10))
    reset_budget_node(token)
    reset_budget_node(token)        # 再来一次，静默忽略
    assert current_budget_node() is None


@pytest.mark.parametrize("quota,ratio,expect", [
    (0, 1.0, 0),        # 没额度，批不出来
    (100, 0.0, 0),      # 占比 0，一块都不给
    (100, 1.0, 100),    # 全给
])
def test_reserve_edge_cases(quota, ratio, expect):
    root = BudgetNode("root", quota=quota)
    assert root.reserve("x", 999, ratio, min_child_steps=1) == expect
