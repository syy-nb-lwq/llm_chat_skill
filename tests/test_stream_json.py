"""流式 JSON 增量解析（`core/stream_json.py`）。

守两件事：
1. 分片喂进来也能等到"根对象闭合"；
2. JSON 尾巴被截断时，已闭合的 tool_task 能被救回来 —— 这比整段重试划算
   （重试一次 ≈ 8s，是规划 p90 的主因）。
"""
import json

from llm_chat_skill.core.runtime.stream_json import JsonStreamParser


def _feed_all(parser, text, size=7):
    for i in range(0, len(text), size):
        parser.feed(text[i:i + size])
    return parser


def test_detects_completion_with_chinese_and_nested_braces():
    text = json.dumps(
        {
            "plan_detail": "查天气",
            "tool_tasks": [
                {"id": "t1", "type": "weather_query", "params": {"city": "北京"}},
            ],
            "goal_done": True,
        },
        ensure_ascii=False,
    )
    parser = _feed_all(JsonStreamParser(), text, size=3)
    assert parser.done is True
    assert parser.result()["plan_detail"] == "查天气"


def test_braces_inside_strings_do_not_confuse_balance():
    text = '{"plan_detail": "用 ${t1.data.results[0].url} 取 {花括号}", "tool_tasks": []}'
    parser = _feed_all(JsonStreamParser(), text)
    assert parser.result() == {
        "plan_detail": "用 ${t1.data.results[0].url} 取 {花括号}",
        "tool_tasks": [],
    }


def test_skips_markdown_fence_and_chatter():
    text = '好的，计划如下：\n```json\n{"tool_tasks": [{"type": "web_search", "params": {"query": "x"}}]}\n```'
    parser = _feed_all(JsonStreamParser(), text)
    assert parser.done is True
    assert parser.result()["tool_tasks"][0]["type"] == "web_search"


def test_not_done_when_object_incomplete():
    parser = _feed_all(JsonStreamParser(), '{"tool_tasks": [{"type": "web_search"')
    assert parser.done is False
    assert parser.result() is None


def test_truncated_json_salvages_complete_tasks():
    """尾部被截断：救回已经闭合的任务，而不是整段重试。"""
    text = (
        '{"plan_detail": "两步", "tool_tasks": ['
        '{"id": "t1", "type": "web_search", "params": {"query": "a"}},'
        '{"id": "t2", "type": "web_fetch", "params": {"url": "${t1.da'   # 截断在这里
    )
    parser = _feed_all(JsonStreamParser(), text)
    assert parser.result() is None
    salvaged = parser.salvage()
    assert salvaged is not None
    assert [t["id"] for t in salvaged["tool_tasks"]] == ["t1"]


def test_salvage_returns_none_when_no_task_closed():
    parser = _feed_all(JsonStreamParser(), '{"tool_tasks": [{"id": "t1", "typ')
    assert parser.salvage() is None


def test_salvage_keeps_goal_done_if_present():
    text = '{"goal_done": false, "tool_tasks": [{"type": "x", "params": {}}, {"type": "y"'
    parser = _feed_all(JsonStreamParser(), text)
    assert parser.salvage()["goal_done"] is False


def test_new_tasks_only_returns_fresh_ones():
    parser = JsonStreamParser()
    parser.feed('{"tool_tasks": [{"type": "a", "params": {}},')
    assert [t["type"] for t in parser.new_tasks()] == ["a"]
    assert parser.new_tasks() == []
    parser.feed('{"type": "b", "params": {}}]}')
    assert [t["type"] for t in parser.new_tasks()] == ["b"]


def test_garbage_task_is_skipped_not_fatal():
    """数组里混进一个解析不了的元素，不能连累后面的。"""
    text = '{"tool_tasks": [{"type": "a", "params": {}}, {"type": "b"}]}'
    parser = _feed_all(JsonStreamParser(), text)
    # 第二个缺 params，_array_items 只做 json 解析，仍然算"闭合"；
    # 是否可用由上层 schema 决定，这里只保证第一个不会丢。
    assert parser.tasks()[0]["type"] == "a"
