"""Configuration loaded from .env via pydantic-settings."""
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from llm_chat_skill.infra.paths import REPO_ROOT


class ConfigError(RuntimeError):
    """Raised when required runtime configuration is missing or invalid."""


class Config(BaseSettings):
    """Application configuration."""

    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Providers
    default_provider: str = Field("openai", description="Default LLM provider")
    openai_api_key: str = Field("", description="OpenAI API key")
    openai_base_url: str = Field("https://api.openai.com/v1")
    openai_model: str = Field("gpt-4o-mini")
    anthropic_api_key: str = Field("", description="Anthropic API key")
    anthropic_model: str = Field("claude-sonnet-4-20250514")
    local_base_url: str = Field("http://localhost:11434")
    local_model: str = Field("llama3.2")

    # Runtime
    temperature: float = Field(0.7, ge=0.0, le=2.0)
    skills_path: Path = Field("skills")
    memory_path: Path = Field("memory")
    vector_path: Path = Field("vector_store")
    session_ttl_s: int = Field(3600, ge=60)
    # 每轮分阶段耗时落盘(memory/audit/traces.jsonl),用于定位"为什么慢"
    trace_enabled: bool = Field(True, description="Record per-turn stage latency")
    # 浏览器来源白名单（CORS 与 WebSocket 握手共用一份判据）。
    # 逗号分隔；`*` = 不限制（等于把 agent 对所有网页敞开，不建议）。
    # 局域网访问要把前端实际地址写进来，例如 http://192.168.1.10:3000
    #
    # 3000 / 5173 是脚手架默认值；**8888 是本项目前端实际端口**
    # （`frontend/vite.config.js`）。少了它，浏览器发起的 /pubsub 握手会被
    # 判成陌生来源直接 close(1008)，前端看起来"连不上"，而 HTTP 轮询仍正常
    # —— 排查时很容易误判成 WS 服务本身的问题。
    cors_allowed_origins: str = Field(
        "http://localhost:3000,http://127.0.0.1:3000,"
        "http://localhost:5173,http://127.0.0.1:5173,"
        "http://localhost:8888,http://127.0.0.1:8888",
        description="允许访问后端的浏览器 origin（逗号分隔，* = 不限制）",
    )

    # Logging
    log_level: str = Field("INFO")
    log_to_file: bool = Field(False)
    log_dir: Path = Field("logs")

    # Feature flags
    skill_dag_enabled: bool = Field(False)
    self_evolution_enabled: bool = Field(False)
    multi_provider_enabled: bool = Field(False, description="Enable multiple providers")
    # 「确认上一轮方案」直接进入执行（2026-12-04）。
    #
    # 实机事故：用户说"好的""按你说的来"，L1 判成闲聊 → 0 个工具 →
    # agent 又问一遍、或描述了根本没发生的执行。系统里原本没有"确认"这个概念。
    #
    # 只在**上一轮确实留了待确认方案**时才接管，闲聊里的"好的"不受影响；
    # 万一误判，把这个开关关掉即可退回原行为。
    confirm_resume_enabled: bool = Field(
        True, description="Treat short confirmations as 'execute the previous proposal'"
    )
    # 长期记忆(用户画像):默认开启 —— 记忆分层方案的 P0 接线
    semantic_memory_enabled: bool = Field(True, description="Enable semantic memory")
    soul_enabled: bool = Field(False, description="Enable soul system")

    # Embeddings
    # 留空 = **不启用向量检索**(只用 FTS + 画像常驻注入)。
    # 只有配了真实 provider(openai / local)才打开语义通道;
    # "mock" 是随机向量,拿它做语义检索比不检索更差,详见 infra/embedding.py。
    embedding_provider: str = Field(
        "", description="Embedding provider: openai|local (空=不启用向量检索)"
    )
    embedding_api_key: str = Field("", description="Embedding API key")
    embedding_base_url: str = Field("https://api.openai.com/v1")
    embedding_model: str = Field("text-embedding-3-small")
    embedding_dimension: int = Field(1536)
    embedding_min_similarity: float = Field(
        0.35, description="向量通道的最小余弦相似度(低于此值不进入融合)"
    )

    # Soul / MCP / intent
    soul_path: Path = Field("soul/SOUL.md")
    mcp_enabled: bool = Field(False, description="Enable MCP tools")
    mcp_servers: str = Field("", description="MCP servers JSON array")
    # 代码执行工具(python_exec / write_script / list_scripts)
    #
    # **这是个安全开关,不是功能开关。** 执行的是 LLM 生成的代码。
    # 默认开是因为当前形态是"团队内部/单机"使用;一旦对外开放给不可信用户,
    # 必须关掉,或者换成容器隔离(子进程隔离 = 崩溃隔离,不是安全边界)。
    code_exec_enabled: bool = Field(
        True, description="Enable python_exec / write_script tools"
    )
    code_exec_timeout_s: int = Field(
        30, description="代码执行超时秒数(上限 300)"
    )
    # 工具自增长:允许 agent 自己提出并注册新工具
    #
    # **这是能力开关,也是权限开关。** 打开后 agent 可以:
    #   - 用 create_tool 造声明式 HTTP 工具(只读的会立即生效)
    #   - 造脚本类工具(需人工批准)
    # 关闭后 create_tool / list_created_tools 不会被注册,
    # 已发布的工具仍然可用(它们已经存在了)。
    tool_creation_enabled: bool = Field(
        True, description="Allow the agent to create new tools"
    )
    # 子智能体:允许主智能体把互不依赖的子任务派出去并行做
    subagents_enabled: bool = Field(
        True, description="Allow the agent to spawn subagents"
    )
    subagent_max_concurrent: int = Field(
        3, description="同一时刻最多几个子智能体"
    )
    subagent_timeout_s: int = Field(
        90, description="单个子智能体的超时秒数"
    )
    subagent_max_depth: int = Field(
        3, ge=1, le=5,
        description="委派树最大深度(1=只有一层子智能体;3=main→协调者→执行者)",
    )
    # 委派授权（docs/29 §3.4 / §13）：关掉后所有角色都派不出活，回到两层结构。
    # 这是分层的**一行回退**开关，不需要回滚代码。
    subagent_delegate_enabled: bool = Field(
        True, description="允许有 delegate 能力的角色再派子智能体(关掉即回到两层)"
    )
    # 委派树节点总数闸门（docs/29 §5.3）：深度 × 扇出理论上能到 85 个节点，
    # 这个数字才是最接近真实成本的闸门。
    subagent_max_tree_nodes: int = Field(
        12, ge=1, le=64, description="一次 turn 内委派树最多几个节点(含根)"
    )
    # 委派判据（docs/29 §4）：达到阈值才拆。这组参数**只在
    # `core/delegation.py` 里被读**，改这里不会影响 worker 的行为。
    delegation_score_threshold: int = Field(
        3, ge=1, le=10, description="委派判据分数阈值(越高越保守)"
    )
    delegation_score_margin: int = Field(
        0, ge=0, le=5, description="灰区宽度(0=没有灰区,模型提议无加分空间)"
    )
    delegation_min_child_steps: int = Field(
        15, ge=1, description="单个子任务最少步数(低于此不值得派)"
    )
    delegation_max_fanout: int = Field(
        4, ge=1, le=8, description="单层最多派几个子任务"
    )
    # 预算树（docs/29 §6）：父的用量包含全部后代。关掉即回到"各记各的"。
    subagent_budget_tree_enabled: bool = Field(
        True, description="递归委派时用预算树约束总步数(关掉=各节点独立记账)"
    )
    # 步数预算（docs/28 §3.2）：角色自己的 `budget.max_steps` 才是准的，
    # 这里只是**上限熔断** —— 别再用 min() 把角色预算压扁（旧 bug 见 docs/28 D2）。
    subagent_max_steps: int = Field(
        120, ge=1, description="子智能体步数上限(熔断,角色预算优先)"
    )
    subagent_max_cycles_fuse: int = Field(
        30, ge=1, description="子智能体 cycle 熔断(不是预算)"
    )
    # 协作 QUERY 的看门狗租约（docs/25 决策 #1：不设定死超时，定时续约）
    subagent_lease_ttl_s: float = Field(
        5.0, gt=0, description="协作 QUERY 的看门狗租约时长(秒)"
    )
    subagent_lease_grace_s: float = Field(
        2.0, ge=0, description="续约失败后宽限多久判对方失联(秒)"
    )
    # 编排落库(docs/27 F6-4):把协作批次存下来,跨轮可续跑;关掉即回到"一轮即弃"
    orchestration_persist_enabled: bool = Field(
        True, description="把协作批次落库(memory/orchestration.db),跨轮可续跑"
    )
    orchestration_db_path: str = Field(
        "", description="编排库路径,空 = <repo>/memory/orchestration.db"
    )
    orchestration_retention_days: int = Field(
        14, ge=1, description="已收尾批次保留天数,过期清理"
    )
    orchestration_owner_stale_s: float = Field(
        300.0, gt=0, description="批次心跳多久没更新视为已死(可续跑,秒)"
    )
    # 自动返工(docs/27 §6.5):验收不过换执行身份重做;0 = 关闭
    subagent_max_rework_attempts: int = Field(
        1, ge=0, description="单节点最多返工几次(1 = 最多执行 2 次)"
    )
    subagent_rework_total_budget: int = Field(
        0, ge=0, description="整批返工总量上限,0 = 自动取 max(1, ⌈节点数/2⌉)"
    )
    # 目标循环:一轮没做完就继续做下一轮
    #
    # **默认开启,但循环由规划层驱动** —— 规划层每次输出 `goal_done`,
    # 只有它明确说"还没完"才会进入下一轮。所以简单问答的行为和以前完全一样。
    goal_loop_enabled: bool = Field(
        True, description="Enable multi-round goal loop"
    )
    # 计量单位改成 step（docs/28 §2）：这是**步数预算**，不是"轮数"
    goal_max_steps: int = Field(
        120, ge=1, description="目标循环的步数预算(LLM 调用 + 工具执行)"
    )
    # 熔断 ≠ 预算：只在"模型疯了/代码死循环"时触发
    goal_max_cycles: int = Field(
        8, ge=1,
        validation_alias=AliasChoices("goal_max_cycles", "goal_max_rounds"),
        description="目标循环最多几个 cycle(熔断,不是预算)",
    )
    goal_time_budget_s: int = Field(
        300, description="目标循环总时长预算(秒),超了就收尾"
    )
    # 收敛判定与预算续借（docs/28 §4 / §3.3）
    convergence_policy: Literal["v2", "legacy"] = Field(
        "v2", description="收敛判定策略:v2 = 断言驱动(新), legacy = 旧 goal_done 语义"
    )
    auto_grant_steps: int = Field(
        0, ge=0,
        description="主链撞预算时自动追加的步数;0 = 不自动批(如实报告,由用户决定)",
    )
    no_progress_k: int = Field(
        2, ge=1, description="连续几个 cycle 无新证据判为无进展"
    )
    # L3 策略自评：每次多一次模型调用。默认关 —— 关掉退化成确定性规则
    # （动作签名重复 → 判 stuck），仍防打转，只是不会主动说"做不到"。
    convergence_llm_judge_enabled: bool = Field(
        False, description="L3 策略自评是否用 LLM（默认关，省一次调用）"
    )
    # 方法论自增长：做成一件多步任务后，把过程提炼成技能草稿
    #
    # 默认开启，但**提炼出来的技能是草稿，不会自动生效** ——
    # 垃圾技能比没有技能更糟（会污染检索、占用注入预算、可能被误选），
    # 所以必须人批准才进技能库。
    skill_harvest_enabled: bool = Field(
        True, description="Harvest skills from successful tasks"
    )
    # 工具自修复：agent 自己造的工具反复失败时，让它自动出一版修正
    #
    # **只修 agent 自己造的**（能找到 create_tool 提案的）。
    # 内置工具的源码绝不自动改写 —— 那是我们的代码，不是 agent 的产物。
    tool_repair_enabled: bool = Field(
        True, description="Auto-repair agent-created tools when they keep failing"
    )
    # L1 闭集判别层:默认复用主模型,intent_model 留空即复用
    intent_l1_enabled: bool = Field(True, description="Enable L1 closed-set intent classifier")
    intent_l1_threshold: float = Field(0.75, description="Confidence threshold to decide at L1")
    intent_model: str = Field("", description="Optional model override for L1 (empty = main model)")
    # L2 规划：流式 + 边生成边解析。
    #
    # 收益有两块：①根对象一闭合就停读；②JSON 尾部被截断时能救回已经闭合的
    # tool_task，不用整段重试（重试一次 ≈ 8s，是规划 p90 的主因）。
    # 留一个开关是因为各家 provider 的流式行为不完全一致，出问题能一行退回。
    planner_stream_enabled: bool = Field(
        True, description="Stream L2 planning and parse incrementally"
    )

    # 认证：本地单用户，已无鉴权。以下两个字段仅为兼容旧 .env 保留，不再生效。
    owner_token: str = Field("", description="[已废弃] Owner token for admin APIs")
    session_secret: str = Field("", description="[已废弃] Session token signing secret")

    def validate(self) -> None:
        """Validate startup configuration."""
        if self.multi_provider_enabled:
            if not self.openai_api_key and not self.anthropic_api_key:
                raise ConfigError(
                    "Multi-provider mode requires OPENAI_API_KEY or ANTHROPIC_API_KEY."
                )
            return

        # 纯本地部署（Ollama / LocalProvider）不需要任何云 key ——
        # local provider 在 registry.py 无条件注册，validate 不该硬性要求 OPENAI_API_KEY，
        # 否则 DEFAULT_PROVIDER=local 的离线部署根本起不来。
        if getattr(self, "default_provider", "") == "local":
            return
        if not self.openai_api_key:
            raise ConfigError(
                "OPENAI_API_KEY is not configured. Set it in .env or copy from .env.example."
            )

    def set_feature_flag(self, name: str, value: bool, *, persist: bool = True) -> bool:
        """Update a boolean feature flag and optionally persist it to .env."""
        if not hasattr(self, name):
            raise ConfigError(f"Unknown config field: {name}")

        current = getattr(self, name)
        if not isinstance(current, bool):
            raise ConfigError(f"Config field is not boolean: {name}")

        setattr(self, name, bool(value))
        if persist:
            self._persist_env_var(name.upper(), "true" if value else "false")
        return getattr(self, name)

    def _persist_env_var(self, key: str, value: str) -> None:
        env_path = Path(self.model_config.get("env_file") or ".env")
        lines = []
        if env_path.exists():
            lines = env_path.read_text(encoding="utf-8").splitlines()

        new_line = f"{key}={value}"
        replaced = False
        for idx, line in enumerate(lines):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.split("=", 1)[0].strip().upper() == key:
                lines[idx] = new_line
                replaced = True
                break

        if not replaced:
            lines.append(new_line)

        env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


config = Config()


def get_confirm_resume_enabled() -> bool:
    """「确认上一轮方案」直接进入执行（2026-12-04）。"""
    return bool(getattr(config, "confirm_resume_enabled", True))


def get_self_evolution_enabled() -> bool:
    """统一的 feature flag 查询入口,所有模块都应使用此函数。"""
    return bool(getattr(config, "self_evolution_enabled", False))
