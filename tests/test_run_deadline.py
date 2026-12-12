"""実行の締切（deadline）と遷移数の絶対上限。

締切は `NodeContext.deadline`（`time.monotonic()` の値）で渡す。Runner は
(1) トップレベルの各反復 (2) foreach の各要素の前 (3) ノード呼び出しの前 に確かめ、
過ぎていれば `RUN_DEADLINE_EXCEEDED` で止まる。締切を過ぎた後に始まる委譲呼び出しは無い。

遷移数の上限はステップ数に比例する分に加えて、ステップ数に左右されない絶対上限を持つ
（フローの作り手がステップを水増しして上限を引き上げられないように）。
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from gwr.adapters.fakes import FakeLLMAdapter
from gwr.adapters.llm import LLMRequest, LLMResponse
from gwr.app import WorkflowApp
from gwr.envelope import Envelope
from gwr.nodes.base import NodeContext
from gwr.registry import build_default_registry
from gwr.runner import MAX_STEP_TRANSITIONS, Runner, RunnerError
from tests.conftest import make_test_registry

DEADLINE_SECONDS = 0.2
CALL_SECONDS = 0.01


class SlowFakeLLM(FakeLLMAdapter):
    """呼ばれた時刻を記録し、少し待ってから固定応答を返す Fake。"""

    def __init__(self) -> None:
        super().__init__()
        self.started: list[float] = []

    def predict(self, request: LLMRequest) -> LLMResponse:
        self.started.append(time.monotonic())
        time.sleep(CALL_SECONDS)
        return super().predict(request)


LLM_STEP: dict[str, Any] = {
    "id": "ask",
    "type": "llm",
    "in": {"question": "x"},
    "out": "vars.msg",
}


def _ctx(llm: SlowFakeLLM, deadline: float | None) -> NodeContext:
    return NodeContext(adapters={"llm": llm}, deadline=deadline)


def test_top_level_loop_stops_at_deadline_and_no_call_starts_after_it():
    llm = SlowFakeLLM()
    steps = [{**LLM_STEP, "next": "ask"}]  # 自分へ戻る＝止めなければ上限まで回る
    deadline = time.monotonic() + DEADLINE_SECONDS
    with pytest.raises(RunnerError) as ei:
        Runner(build_default_registry()).run(steps, Envelope(), _ctx(llm, deadline))
    assert ei.value.reason == "RUN_DEADLINE_EXCEEDED"
    assert llm.started, "締切前には呼ばれているはず"
    assert all(t < deadline for t in llm.started)
    assert time.monotonic() < deadline + 1.0  # 締切から大きく遅れずに止まる


def test_foreach_stops_midway_at_deadline():
    llm = SlowFakeLLM()
    steps = [
        {
            "id": "loop",
            "type": "foreach",
            "foreach": "$.vars.items",
            "as": "item",
            "body": ["ask"],
        },
        LLM_STEP,
    ]
    env = Envelope()
    env.set("vars.items", list(range(1000)))
    deadline = time.monotonic() + DEADLINE_SECONDS
    with pytest.raises(RunnerError) as ei:
        Runner(build_default_registry()).run(steps, env, _ctx(llm, deadline))
    assert ei.value.reason == "RUN_DEADLINE_EXCEEDED"
    assert 0 < len(llm.started) < 1000
    assert all(t < deadline for t in llm.started)


def test_node_call_is_checked_even_within_one_iteration():
    """1 反復の中で締切を過ぎたら、次のノードは呼ばない（反復境界を待たない）。"""
    llm = SlowFakeLLM()
    steps = [
        {
            "id": "loop",
            "type": "foreach",
            "foreach": "$.vars.items",
            "as": "item",
            "body": ["a1", "a2", "a3"],
        },
        {**LLM_STEP, "id": "a1"},
        {**LLM_STEP, "id": "a2"},
        {**LLM_STEP, "id": "a3"},
    ]
    env = Envelope()
    env.set("vars.items", [1])
    # 最初の呼び出し中に締切が来る＝2 つ目のノードの前で止まる
    deadline = time.monotonic() + CALL_SECONDS / 2
    with pytest.raises(RunnerError) as ei:
        Runner(build_default_registry()).run(steps, env, _ctx(llm, deadline))
    assert ei.value.reason == "RUN_DEADLINE_EXCEEDED"
    assert len(llm.started) <= 1


def test_no_deadline_keeps_previous_behaviour():
    llm = SlowFakeLLM()
    env = Runner(build_default_registry()).run([LLM_STEP], Envelope(), _ctx(llm, None))
    assert env.get("vars.msg") == "（モック出力）"


def test_invoke_maps_deadline_to_its_own_user_message():
    flow = """version = "1"

[[steps]]
id = "ask"
type = "llm"
in = { question = "x" }
out = "vars.msg"
next = "ask"

[[outputs]]
key = "msg"
from = "$.vars.msg"
type = "text"
"""
    llm = SlowFakeLLM()
    app = WorkflowApp.from_toml(flow, adapters={"llm": llm})
    result = app.invoke({}, deadline=time.monotonic() + DEADLINE_SECONDS)
    assert result["error"]["reason"] == "RUN_DEADLINE_EXCEEDED"
    assert result["outputs"] != "処理を完了できませんでした。"  # 個別の文言を返す


# --- 遷移数の絶対上限 ----------------------------------------------------
def _self_loop_with_padding(padding: int) -> list[dict[str, Any]]:
    """自分へ戻り続ける 1 step と、到達しない埋め草 step の並び。"""
    steps: list[dict[str, Any]] = [
        {"id": "spin", "type": "test.echo", "in": {"value": 1}, "out": "vars.x", "next": "spin"}
    ]
    steps += [
        {"id": f"pad{i}", "type": "test.echo", "in": {"value": i}, "out": f"vars.p{i}"}
        for i in range(padding)
    ]
    return steps


def test_step_limit_has_an_absolute_cap_independent_of_step_count():
    with pytest.raises(RunnerError) as ei:
        Runner(make_test_registry()).run(_self_loop_with_padding(200), Envelope())
    assert ei.value.reason == "STEP_LIMIT_EXCEEDED"
    assert f"max_iters={MAX_STEP_TRANSITIONS}" in ei.value.detail


def test_small_flows_keep_the_proportional_limit():
    with pytest.raises(RunnerError) as ei:
        Runner(make_test_registry()).run(_self_loop_with_padding(0), Envelope())
    assert ei.value.reason == "STEP_LIMIT_EXCEEDED"
    assert "max_iters=2000" in ei.value.detail
