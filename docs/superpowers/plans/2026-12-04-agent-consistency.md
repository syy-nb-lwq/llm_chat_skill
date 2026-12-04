# 2026-12-04 agent 一致性修复（前后不一致 / 任务没做完）

## 背景

复盘会话 `s-1796370338270-5e59aadc`（2026-12-04 15:52–16:01，用户要求生成 90 秒武侠短剧）发现两类问题：

1. **给了凭据还要再问**：用户 15:52 给了 `base_url` + `key` + 模型名，15:56 那轮 agent 探测接口时用的是假 token `sk-test`，15:58 用户重贴 key，16:00 那一轮 agent 又说"需要你提供 base_url 和 api_key"。
2. **任务没做完却声称做完了**：16:00 那轮 4 个工具 3 个失败，agent 回答"成片已经有了，不用等那条异步链路"，让用户去看 2026-11-18 的旧 mp4；它自己计划的 `竹影剑决_成片.mp4` 从未生成（`python_exec` 被 `subprocess` 黑名单拦截）。

### 证据（可复核）

- `memory/audit/traces.jsonl`（按 turn_id）：
  - 15:54:29 / 15:56:07 两轮 `intent=chitchat`、`tool_count=0` —— 用户说"好的""按你说的来"，agent 一件工具都没调。
  - 16:00:50 那一轮 `tool_count=4, tool_failed=3`。
- `memory/workspace/_run/s-1796370338270-_8c77ead8/main/` 只有 15:57、15:58 两个脚本 → 15:56 那轮**没有任何代码执行**，但 agent 回复称"这一轮提交…没有拿到返回数据"。
- `memory/workspace/output/` 里 `样片_MiniMax_成片.mp4` 等 mp4 的 mtime 是 **2026-11-18**；`竹影剑决_成片.mp4` 不存在。

### 根因（4 个设计缺口）

| # | 缺口 | 证据位置 |
|---|---|---|
| ① | 凭据/事实只存在对话历史里，而历史有硬预算、老消息整条丢弃 | `agents/orchestrator.py:197`（`max_tokens=1500`）、`core/context.py:270-276`、`core/context.py:296-338` |
| ② | "确认"不是动作：L1 把"好的/按你说的来"判成 chitchat → 零工具 | `agents/manager.py:144-166`、`agents/intents.py` |
| ③ | 工作区清单不带时间戳，却写"最近修改的前 N 个" → 旧文件被当成成片 | `core/workspace_view.py:191-204` |
| ④ | 工具失败无校验，最终回答可引用不存在的文件 | `core/agent_turn.py:128-131`、`core/agent_feedback.py:57` |

### 已确认的口径（用户拍板）

- 修复范围：④ 个全做，顺序 ③ → ④ → ② → ①。
- 凭据：由**用户手动放一次**，系统只记路径、不碰密钥明文。
- 虚假交付：**只追加勘误句**，不改模型原句。
- 不动 `python_exec` 的 `subprocess`/`sys` 黑名单；不引入鉴权/令牌；不删既有设计。
- 新代码不新增 `except Exception`（棘轮只降不升）。

---

### Task 1: 工作区清单带时间戳 + 标出本会话产物（③）

**Files**
- Modify: `core/workspace_view.py`
- Test: `tests/test_workspace_view.py`

**Step 1 — 写失败的测试**

```python
def test_old_file_shows_relative_age(fake_roots):
    """老文件必须带"多久之前"，否则模型会把三周前的文件当刚生成的。"""
    p = fake_roots / "old.mp4"
    p.write_bytes(b"x" * 1024)
    old = time.time() - 16 * 86400
    os.utime(p, (old, old))
    block = wv.build_workspace_block()
    assert "16 天前" in block


def test_fresh_file_shows_刚刚(fake_roots):
    p = fake_roots / "new.md"
    p.write_text("x", encoding="utf-8")
    block = wv.build_workspace_block()
    assert "刚刚" in block


def test_session_artifacts_are_marked(fake_roots, monkeypatch):
    """本轮产物要打 ★ —— 模型据此区分"我刚做的"和"历史遗留"。"""
    (fake_roots / "mine.mp4").write_bytes(b"x")
    (fake_roots / "theirs.mp4").write_bytes(b"x")
    monkeypatch.setattr(wv, "_session_artifact_names", lambda: {"mine.mp4"})
    block = wv.build_workspace_block()
    assert "★" in block
    assert "mine.mp4" in block
```

**Step 2 — 跑测试确认失败**：`pytest tests/test_workspace_view.py -q` → 新增 3 例 FAIL。

**Step 3 — 实现**

在 `core/workspace_view.py` 增加：

```python
#: 相对时间档位（秒）
_AGE_BUCKETS = ((60, "刚刚"), (3600, "分钟前"), (86400, "小时前"), (None, "天前"))


def _format_age(mtime: float, now: float) -> str:
    """把 mtime 变成"多久之前"。档位固定，避免出现"16 天 3 小时前"这种长串。"""
    delta = max(0.0, now - mtime)
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{int(delta // 60)} 分钟前"
    if delta < 86400:
        return f"{int(delta // 3600)} 小时前"
    return f"{int(delta // 86400)} 天前"


def _session_artifact_names() -> Set[str]:
    """本会话已登记的产物文件名（来自工具结果里的 artifacts）。"""
    ...
```

清单每行变成 `- {shown} ({size}, {age})`，★ 标记本会话产物；标题改成 `## 你能访问的文件（按修改时间排序）`；尾部加"只有 ★ 是本次会话生成的，其余是历史遗留，不要当成本轮产物"。

> `_session_artifact_names()` 的数据来源：本轮工具结果里的 artifacts（`core/agent_feedback.py::_collect_artifacts` 已经在算）。清单是**规划层**注入的，规划层发生在工具执行之前，所以这一轮只能拿到"上一轮登记过的产物"——正好够用：模型上一轮做过什么，文件系统里有痕迹。

**Step 4 — 跑测试确认通过**：`pytest tests/test_workspace_view.py -q` → 全绿。

**Step 5 — 提交**：`git commit -m "fix(workspace): 清单带相对时间 + 标出本会话产物"`

---

### Task 2: 交付物存在性校验 + 本轮执行事实块（④）

**Files**
- Create: `core/deliverable_check.py`
- Modify: `agents/orchestrator.py`（回答 prompt 加"本轮执行事实"块）
- Modify: `core/agent_turn.py`（出口硬闸）
- Test: `tests/test_deliverable_check.py`

**Step 1 — 写失败的测试**（`tests/test_deliverable_check.py`）

```python
def test_missing_file_is_flagged(tmp_path):
    from core.deliverable_check import check_answer
    ans = "成片已经生成好了：`output/成片.mp4`"
    out = check_answer(ans, workspace_root=tmp_path, session_artifacts=[])
    assert out.missing  # 指向的文件不存在


def test_existing_session_artifact_passes(tmp_path):
    p = tmp_path / "成片.mp4"
    p.write_bytes(b"x")
    from core.deliverable_check import check_answer
    out = check_answer("成片：`成片.mp4`", workspace_root=tmp_path, session_artifacts=["成片.mp4"])
    assert not out.missing
    assert not out.stale


def test_old_file_is_stale_not_missing(tmp_path):
    p = tmp_path / "老.mp4"
    p.write_bytes(b"x")
    from core.deliverable_check import check_answer
    out = check_answer("给你看 `老.mp4`", workspace_root=tmp_path, session_artifacts=[])
    assert out.stale and not out.missing


def test_failed_tools_force_note():
    from core.deliverable_check import check_answer
    out = check_answer("我给你做了个视频", workspace_root=None,
                       session_artifacts=[], failed_tools=["python_exec"])
    assert out.needs_failure_note


def test_answer_with_failure_mention_needs_no_note():
    from core.deliverable_check import check_answer
    out = check_answer("python_exec 被拦截，没产出文件", workspace_root=None,
                       session_artifacts=[], failed_tools=["python_exec"])
    assert not out.needs_failure_note


def test_plain_text_without_paths_is_untouched(tmp_path):
    from core.deliverable_check import check_answer
    ans = "这段代码用了 os.system，需要改成 pathlib 写法。"
    out = check_answer(ans, workspace_root=tmp_path, session_artifacts=[])
    assert out.annotated == ans
```

**Step 2 — 跑测试确认失败**：`pytest tests/test_deliverable_check.py -q` → 全部 FAIL（模块不存在）。

**Step 3 — 实现 `core/deliverable_check.py`**

```python
"""最终回答的交付物校验 —— 不让 agent 声称交付了不存在的文件。

实机事故（2026-12-04 16:00）：4 个工具失败 3 个，agent 回答"成片已经有了"，
让用户去看三周前的旧 mp4；它自己计划的 `竹影剑决_成片.mp4` 根本没生成。

这里做三件事，全是确定性判断，不指望模型自省：
1. 抽取回答里"看起来像交付物"的路径（白名单扩展名 + 交付语境）；
2. 校验存在性 —— 不存在 → missing；存在但不是本轮产物 → stale；
3. 本轮有工具失败、而回答里没有任何失败表述 → needs_failure_note。

**只追加勘误句，不改模型原句** —— 删改原句容易破坏正常回答。
"""
```

- `DELIVERABLE_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".md", ".docx", ".xlsx", ".pdf", ".pptx", ".html", ".json", ".csv", ".py", ".txt"}`
- 路径候选：`re.finditer(r"[`\"'（(]?([\w\u4e00-\u9fff][^\s`\"'，。；：、）)]{0,80}\.[A-Za-z0-9]{2,5})[`\"'）)]?", ans)`
- 排除：路径里含 `://`、以 `.` 开头（`.env` 之类）、超长的散文片段。
- `CheckResult` dataclass：`missing: List[str]`、`stale: List[str]`、`needs_failure_note: bool`、`annotated: str`。
- `annotate()` 追加中文勘误句：
  - missing → "⚠️ 注意：上面提到的 `X` **并未生成**（文件不存在），本轮没有产出这个文件。"
  - stale → "⚠️ 注意：上面提到的 `X` 是**历史遗留文件**，不是本轮生成的产物。"
  - needs_failure_note → "⚠️ 本轮有工具执行失败（`python_exec`），上述结果中不包含失败工具的部分。"

**Step 4 — 接进回答链路**

- `agents/orchestrator.py`：`_format_tool_results` 之后拼一个"本轮执行事实"块（成功/失败工具名 + 本轮真实产物），并加一句约束"只能引用上面列出的产物"。
- `core/agent_turn.py`：在 `ans = self._ensure_answer(ans)` 之后、`self.context.add_assistant_message(ans, ...)` 之前调用 `check_answer(...)`，把 `annotated` 作为最终答案；同时把 `artifacts` 字段按真实产物给出（`_collect_artifacts` 已有）。

**Step 5 — 跑测试确认通过**：`pytest tests/test_deliverable_check.py tests/test_backend.py -q` → 全绿。

**Step 6 — 提交**：`git commit -m "fix(agent): 交付物存在性校验 + 本轮执行事实块"`

---

### Task 3: 确认即执行（②）

**Files**
- Modify: `agents/orchestrator.py`（最近一条 assistant 消息保留头尾）
- Modify: `agents/manager_types.py`（`PlanResult.awaiting_confirmation`）
- Modify: `agents/manager_planning.py`（识别确认 + 产出待确认计划）
- Modify: `agents/manager.py`（路由：确认 → 执行 pending）
- Modify: `core/agent_turn.py`（本轮不执行 awaiting_confirmation 的计划，登记 pending_action）
- Test: `tests/test_confirm_resume.py`

**Step 1 — 写失败的测试**

```python
def test_confirm_phrase_is_detected():
    from agents.confirm import looks_like_confirm
    assert looks_like_confirm("好的")
    assert looks_like_confirm("按你说的来")
    assert looks_like_confirm("开始吧")
    assert not looks_like_confirm("我有个新问题")


def test_confirm_without_pending_action_is_not_action():
    """没有 pending_action 时，"好的"不能被当成执行指令（避免误伤闲聊）。"""
    from agents.confirm import confirm_resumes_pending
    assert not confirm_resumes_pending("好的", pending_action=None)


def test_confirm_with_pending_action_resumes():
    from agents.confirm import confirm_resumes_pending
    pending = {"summary": "生成第 01 段", "tool_tasks": [{"tool": "python_exec", "params": {}}]}
    assert confirm_resumes_pending("按你说的来", pending_action=pending)


def test_pending_tool_tasks_are_not_executed_when_awaiting_confirmation():
    """awaiting_confirmation 的计划本轮不执行，只登记。"""
    ...
```

**Step 2 — 跑测试确认失败** → FAIL。

**Step 3 — 实现**

- 新增 `agents/confirm.py`：`looks_like_confirm(text)`（短语白名单 + 长度上限）、`confirm_resumes_pending(text, pending_action)`。
- `agents/orchestrator.py::_build_context_block`：最近一条 assistant 消息改成"头 250 + 尾 250"（提案在结尾）。
- `agents/manager_types.py`：`PlanResult` 加 `awaiting_confirmation: bool = False`。
- 规划层：若 L1 判 chitchat 但 `looks_like_confirm(user_input)` 且 `context.metadata.get("pending_action")` 存在 → 走"恢复 pending"路径：直接执行 pending 的 tool_tasks。
- `core/agent_turn.py`：计划带 `awaiting_confirmation=True` 时，本轮不执行工具，把 `{"summary":…, "tool_tasks":…}` 写进 `context.metadata["pending_action"]`。

**Step 4 — 跑测试确认通过**

**Step 5 — 提交**：`git commit -m "feat(confirm): 确认即执行（待确认动作登记 + 确认短语识别）"`

---

### Task 4: 会话事实账本（①）

**Files**
- Create: `core/session_facts.py`
- Modify: `agents/manager_planning.py` / `core/agentkit/sources.py`（注入事实块）
- Test: `tests/test_session_facts.py`

**Step 1 — 写失败的测试**

```python
def test_base_url_and_model_are_captured_from_tool_code():
    from core.session_facts import capture_from_code
    facts = capture_from_code('r = requests.post("http://152.53.208.62:9000/v1/video/generations", json={"model": "Minimax-H3-768p-933-10s"})')
    assert facts["base_url"] == "http://152.53.208.62:9000"
    assert facts["model"] == "Minimax-H3-768p-933-10s"


def test_secret_is_never_written_by_the_system():
    """系统不碰密钥明文 —— 只记路径。"""
    from core.session_facts import capture_from_code
    facts = capture_from_code('headers={"Authorization": "Bearer sk-abcdef123456"}')
    assert "sk-abcdef123456" not in str(facts)


def test_facts_block_only_points_to_secret_file(tmp_path):
    from core.session_facts import build_facts_block, save_facts
    ...
```

**Step 2 — 跑测试确认失败** → FAIL。

**Step 3 — 实现**

- `core/session_facts.py`：
  - `capture_from_code(code) -> Dict`：正则抓 `http(s)://host[:port]` 与 `"model": "..."`；**不抓密钥明文**。
  - `secret_path(session_id) -> Path`：`memory/workspace/_state/<session_id>/secrets.env`。
  - `save_facts(session_id, facts)` / `load_facts(session_id)`：原子写（临时文件 + `replace()`）。
  - `build_facts_block(session_id, facts) -> str`：给 base_url / 模型 / 密钥文件路径（**只给路径**）。
- 注入：在工作区清单块之后追加事实块（`core/agentkit/sources.py` 或 `agents/manager_planning.py` 的 context blocks 构造处）。
- 采集时机：本轮 `python_exec` 的代码里出现了 base_url/model 时登记（真实用过的才算）。

**Step 4 — 跑测试确认通过**

**Step 5 — 提交**：`git commit -m "feat(facts): 会话事实账本，凭据不靠对话历史记"`

---

## 收尾验证

- `ruff check .`
- `python scripts/gen_events_js.py --check`
- `python scripts/check_except_baseline.py`（只降不升；基线 352 vs 现状 363 的历史欠账本次不动）
- `pytest -q`
- `cd frontend; npm run build`
- **会话回放回归**：用 `s-1796370338270-5e59aadc` 的 14 条消息重放，断言最后一轮回答不再出现"成片已经有了"、不再索要 base_url/api_key。

## 不在范围内

- 不放开 `python_exec` 的 `subprocess` / `sys` 黑名单。
- 不引入令牌/鉴权/多租户隔离。
- 不改 `require_auth` 的 no-op 设计。
- 不动 `master`，全部落在 `fix/agent-consistency-2026-12-04`。
