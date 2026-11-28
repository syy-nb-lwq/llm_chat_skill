"""技能数据模型"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Dict, Optional, Literal
import uuid


@dataclass
class SkillStep:
    """技能的一个可执行步骤"""
    id: str                                   # 唯一 id(同 skill 内)
    name: str = ""
    description: str = ""
    tool: Optional[str] = None                # 关联的工具名
    input_schema: Dict = field(default_factory=dict)  # JSON Schema,只用于校验/提示
    params: Dict = field(default_factory=dict)        # 实际传给工具的参数(支持 ${user_input.x} 和 ${step.data.x} 占位符)
    output_schema: Dict = field(default_factory=dict)
    depends_on: List[str] = field(default_factory=list)   # 上游 step id
    parallel_group: Optional[str] = None      # 分组标记(仅元数据,不参与调度)
    template: Optional[str] = None            # 输出模板(可选)
    fallback: Optional[str] = None            # 失败时跳到的 step id
    retry: int = 0
    timeout_s: int = 30

    def to_dict(self) -> Dict:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "tool": self.tool,
            "params": self.params,
            "depends_on": self.depends_on,
            "parallel_group": self.parallel_group,
            "fallback": self.fallback,
            "retry": self.retry,
            "timeout_s": self.timeout_s,
        }


@dataclass
class Skill:
    """技能 = 方法论 + 步骤(DAG)"""
    name: str
    version: str = "1.0.0"
    capability: str = ""                      # 能力描述
    method: str = ""                         # 总方法论(给 Orchestrator)
    patterns: List[str] = field(default_factory=list)    # 触发关键词
    tags: List[str] = field(default_factory=list)
    steps: List[SkillStep] = field(default_factory=list)
    #: 这套技能需要用到的工具名清单。
    #:
    #: 存在意义：子智能体执行任务时应**先看技能、再按技能声明的工具裁剪工具表**，
    #: 而不是把全量工具塞进上下文再从里面挑 —— 后者上下文太长，且容易工具漂移
    #: （模型在全量工具里选错工具）。
    #:
    #: 留空有两种合法语义：
    #:   - 纯判断/方法论技能，本来不需要任何工具（如"回答用户偏好"）
    #:   - 旧技能/提炼遗漏（这种情况应由提炼侧补齐）
    #: 运行时无法区分这两者，所以空清单 → 退回角色/全局工具表，不破坏现有行为。
    required_tools: List[str] = field(default_factory=list)
    examples: List[str] = field(default_factory=list)
    # 回归样例(M3-05):结构化的可复现用例,发布前用来验证新版本没有退化
    # 形如: {"name": str, "input": {...}, "expect": {...}}
    regression: List[Dict] = field(default_factory=list)

    # 元数据
    id: str = field(default_factory=lambda: f"skill_{uuid.uuid4().hex[:8]}")
    source: Literal["builtin", "taught", "imported"] = "builtin"
    author: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())

    # 兼容旧字段(过渡期使用)
    legacy_steps_text: List[str] = field(default_factory=list)

    def has_structured_steps(self) -> bool:
        """是否声明了结构化步骤(DAG 可执行)"""
        return any(s.tool is not None for s in self.steps)

    def tools_needed(self) -> List[str]:
        """这套技能实际需要的工具名（去重、保序）。

        显式声明的 ``required_tools`` 优先；没声明才从 ``steps[].tool`` 聚合。
        这样提炼侧可以直接写清单，旧技能也能靠 steps 自动获得一份。
        """
        if self.required_tools:
            out = []
            for t in self.required_tools:
                if t and t not in out:
                    out.append(t)
            return out
        out = []
        for s in self.steps:
            if s.tool and s.tool not in out:
                out.append(s.tool)
        return out

    def to_dict(self) -> Dict:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "capability": self.capability,
            "method": self.method,
            "patterns": self.patterns,
            "tags": self.tags,
            "steps": [s.to_dict() for s in self.steps],
            "required_tools": self.tools_needed(),
            "examples": self.examples,
            "regression": self.regression,
            "source": self.source,
            "author": self.author,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "active": bool(getattr(self, "active", False)),
        }