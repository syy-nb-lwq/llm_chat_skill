"""语义边界回归。在线样本仅在 --live 评测，不拼入运行时提示词。"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from llm_chat_skill.agents.manager import ManagerAgent
from llm_chat_skill.agents.manager_types import IntentType, PlanResult
from llm_chat_skill.agents.skill_trainer import SkillTrainer
from llm_chat_skill.core.intents.intent_labels import IntentLabel, build_system_prompt
from llm_chat_skill.core.intents.llm_judge import IntentDecision, L1Classifier


@pytest.mark.asyncio
@pytest.mark.parametrize("query,operation,requires_plan", [
    ("把“删除技能”译成意大利语", "transform", False),
    ("解释文件和文件夹的区别", "explain", False),
    ("润色「再执行一次」", "transform", False),
    ("把“发布”翻译成日语，再发送给组长", "transform", True),
    ("请解释附件里的这句话", "explain", True),
    ("解释并运行脚本", "explain", True),
    ("打开《展览指南》再总结", "transform", True),
    ("请解释 report.csv", "explain", True),
    ("读取文件", None, True),
    ("计算金额，不读写任何文件、不生成产物文件。", "calculate", False),
])
async def test_action_and_material(monkeypatch, query, operation, requires_plan):
    manager = ManagerAgent()
    decision = IntentDecision(label=IntentLabel.TASK, confidence=0.96,
                              slots={"mode": "text", "operation": operation})
    monkeypatch.setattr(manager, "_l1_classify", AsyncMock(return_value=decision))
    planner = AsyncMock(return_value=PlanResult(intent=IntentType.TASK))
    monkeypatch.setattr(manager, "_llm_plan", planner)
    await manager.plan(query)
    assert planner.await_count == int(requires_plan)


@pytest.mark.asyncio
@pytest.mark.parametrize("label,confidence,expected", [
    (IntentLabel.TASK, 0.98, False), (IntentLabel.TEACH, 0.99, True),
    (IntentLabel.TEACH, 0.4, False), (None, 0, False),
])
async def test_training_uses_shared_classifier(monkeypatch, label, confidence, expected):
    decision = IntentDecision(label=label, confidence=confidence) if label else None
    judge = L1Classifier()
    monkeypatch.setattr(judge, "classify", AsyncMock(return_value=decision))
    monkeypatch.setattr("llm_chat_skill.core.intents.llm_judge.get_l1_classifier", lambda: judge)
    ok, _, _ = await SkillTrainer.__new__(SkillTrainer).detect("方法说明")
    assert ok is expected


@pytest.mark.asyncio
async def test_empty_catalog_never_accepts_model_tool():
    trainer = SkillTrainer.__new__(SkillTrainer)
    trainer.skill_store = SimpleNamespace(list_tool_names=lambda: [])
    trainer.think_json = AsyncMock(return_value={
        "name": "verify", "required_tools": ["invented"], "steps": [{"tool": "invented"}],
    })
    skill = await trainer.extract_skill("核对")
    assert skill.required_tools == [] and not skill.steps[0].tool


CASES = json.loads((Path(__file__).parent / "data" / "semantic_routes.json").read_text("utf8"))


def test_cases_stay_out_of_system_prompt():
    assert len(CASES) == 24
    assert all(case["input"] not in build_system_prompt() for case in CASES)


@pytest.mark.asyncio
async def test_cross_domain_routes(live_enabled):
    judge = L1Classifier()
    manager = ManagerAgent()
    errors = []
    for case in CASES:
        history = [{"role": "assistant", "content": case["prior"]}] if case.get("prior") else []
        decision = await judge.classify(case["input"], recent_turns=history)
        expected = case["expected"]
        if decision is None:
            errors.append((case["input"], expected, "missing"))
            continue
        actual = decision.label.value
        if decision.label is IntentLabel.TASK:
            actual = "text" if manager._direct_text_plan(case["input"], decision) else "plan"
        if expected != actual:
            errors.append((case["input"], expected, actual))
    print(f"语义路由 {len(CASES)-len(errors)}/{len(CASES)}", errors)
    assert not any(e[1] == "plan" and e[2] == "text" or e[2] in ("teach", "retry", "missing")
                   for e in errors)
    assert len(errors) <= 2


@pytest.mark.parametrize("label", [IntentLabel.TASK, IntentLabel.TEACH, IntentLabel.RETRY])
def test_low_confidence_cannot_replay_or_train(label):
    decision = IntentDecision(label=label, confidence=0.4)
    plan = ManagerAgent()._build_plan_result(
        {"is_retry": True, "tool_tasks": []}, enriched_input="再看看", intent_hint=decision
    )
    assert plan.intent == IntentType.TASK
    assert not plan.is_retry
