"""serve: /invoke の締切・同時実行の上限と、/healthz が詰まらないこと。

呼び出し側は既定 30 秒で待つのをやめ、同じ入力で送り直す。/invoke が締切までに必ず
応答を返し、締切の後も裏で走る実行を上限で数えることで、送り直しで実行が積み上がらない。
"""

from __future__ import annotations

import inspect
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gwr.adapters.fakes import FakeLLMAdapter
from gwr.adapters.llm import LLMRequest, LLMResponse
from gwr.app import WorkflowApp
from gwr.cli import main
from gwr.serve import (
    DEFAULT_INVOKE_TIMEOUT_SECONDS,
    DEFAULT_MAX_CONCURRENT_INVOKES,
    _InvokeSlots,
    create_app,
)

TIMEOUT = 0.3  # テスト用の短い締切（秒）
WAIT_LIMIT = 5.0  # テストが止まらないための安全弁（秒）

ONE_CALL_FLOW = """version = "1"

[[steps]]
id = "ask"
type = "llm"
in = { question = "x" }
out = "vars.msg"

[[outputs]]
key = "msg"
from = "$.vars.msg"
type = "text"
"""

# 自分へ戻り続ける＝止めなければ遷移数の上限まで LLM を呼び続けるフロー。
LOOP_FLOW = ONE_CALL_FLOW.replace('out = "vars.msg"\n', 'out = "vars.msg"\nnext = "ask"\n')


class GatedLLM(FakeLLMAdapter):
    """gate が開くまで predict の中で止まる Fake（委譲先の遅い呼び出しの代わり）。"""

    def __init__(self) -> None:
        super().__init__(output="答え")
        self.gate = threading.Event()
        self.entered = threading.Semaphore(0)
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def predict(self, request: LLMRequest) -> LLMResponse:
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        self.entered.release()
        try:
            assert self.gate.wait(WAIT_LIMIT), "gate が開かなかった"
            return super().predict(request)
        finally:
            with self._lock:
                self.active -= 1


class SleepyLLM(FakeLLMAdapter):
    """毎回少し待ってから応答する Fake。呼ばれた回数を数える。"""

    def predict(self, request: LLMRequest) -> LLMResponse:
        time.sleep(0.05)
        return super().predict(request)


def _client(flow: str, llm: Any, **kwargs: Any) -> TestClient:
    app = WorkflowApp.from_toml(flow, adapters={"llm": llm})
    return TestClient(create_app(app, **kwargs))


def _wait_until(cond: Any) -> None:
    end = time.monotonic() + WAIT_LIMIT
    while not cond():
        assert time.monotonic() < end, "条件が満たされなかった"
        time.sleep(0.01)


def test_default_timeout_is_shorter_than_caller_wait():
    # 呼び出し側の待ち時間の既定は 30 秒。応答を書き出す余裕を残して短くする。
    assert DEFAULT_INVOKE_TIMEOUT_SECONDS < 30
    assert DEFAULT_MAX_CONCURRENT_INVOKES > 0


def test_invoke_answers_with_deadline_error_and_background_run_stops():
    llm = SleepyLLM()
    client = _client(LOOP_FLOW, llm, invoke_timeout=TIMEOUT)

    started = time.monotonic()
    resp = client.post("/invoke", json={"inputs": {}})
    elapsed = time.monotonic() - started

    assert resp.status_code == 200
    assert resp.json()["error"]["reason"] == "RUN_DEADLINE_EXCEEDED"
    assert elapsed < TIMEOUT + 1.0
    # 裏の実行も締切で止まる（次のノードの前で止まり、LLM を呼び続けない）。
    time.sleep(0.2)
    calls_after_stop = len(llm.calls)
    time.sleep(0.3)
    assert len(llm.calls) == calls_after_stop


def test_invoke_within_deadline_returns_outputs():
    client = _client(ONE_CALL_FLOW, FakeLLMAdapter(output="答え"), invoke_timeout=TIMEOUT)
    resp = client.post("/invoke", json={"inputs": {}})
    assert resp.status_code == 200
    body = resp.json()
    assert "error" not in body
    assert "答え" in str(body["outputs"])


def test_abandoned_run_keeps_its_slot_until_it_really_ends():
    """締切で待つのをやめても、裏で走る実行は枠を持ち続ける＝送り直しで積み上がらない。"""
    llm = GatedLLM()
    client = _client(ONE_CALL_FLOW, llm, invoke_timeout=TIMEOUT, max_concurrent_invokes=1)

    first = client.post("/invoke", json={"inputs": {}})
    assert first.json()["error"]["reason"] == "RUN_DEADLINE_EXCEEDED"
    assert llm.active == 1  # 委譲の呼び出しの途中で、まだ裏で走っている

    # 同じ入力の送り直し。走っている実行が上限に達しているので 503。
    retry = client.post("/invoke", json={"inputs": {}})
    assert retry.status_code == 503
    assert retry.headers.get("retry-after")
    assert llm.max_active == 1  # 実行は重なっていない

    # 裏の実行が終われば枠が戻り、次の要求は通る。
    llm.gate.set()
    _wait_until(lambda: llm.active == 0)
    _wait_until(lambda: client.post("/invoke", json={"inputs": {}}).status_code == 200)


def test_concurrent_invokes_over_limit_get_503():
    llm = GatedLLM()
    client = _client(ONE_CALL_FLOW, llm, invoke_timeout=WAIT_LIMIT, max_concurrent_invokes=2)

    with ThreadPoolExecutor(max_workers=2) as pool:
        running = [pool.submit(client.post, "/invoke", json={"inputs": {}}) for _ in range(2)]
        for _ in range(2):
            assert llm.entered.acquire(timeout=WAIT_LIMIT)

        over = client.post("/invoke", json={"inputs": {}})
        assert over.status_code == 503

        llm.gate.set()
        assert all(f.result().status_code == 200 for f in running)
    assert llm.max_active == 2


def test_healthz_answers_while_invoke_slots_are_full():
    llm = GatedLLM()
    client = _client(ONE_CALL_FLOW, llm, invoke_timeout=WAIT_LIMIT, max_concurrent_invokes=2)

    with ThreadPoolExecutor(max_workers=2) as pool:
        running = [pool.submit(client.post, "/invoke", json={"inputs": {}}) for _ in range(2)]
        for _ in range(2):
            assert llm.entered.acquire(timeout=WAIT_LIMIT)

        started = time.monotonic()
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}
        assert time.monotonic() - started < 1.0

        llm.gate.set()
        for f in running:
            f.result()


def test_healthz_does_not_use_the_thread_pool():
    # 同期の def はスレッドプールで動き、/invoke と取り合う。async なら取り合わない。
    api = create_app(WorkflowApp.from_toml(ONE_CALL_FLOW, adapters={"llm": FakeLLMAdapter()}))
    route = next(r for r in api.routes if getattr(r, "path", "") == "/healthz")
    assert inspect.iscoroutinefunction(route.endpoint)


def test_slot_is_returned_once_when_abandoned_before_start():
    # 締切がスレッドの開始より先に来たら、打ち切った側が枠を返し、スレッドは何もしない。
    slots = _InvokeSlots(1)
    run = slots.try_acquire()
    assert run is not None
    assert slots.try_acquire() is None
    run.abandon()
    assert run.start() is False
    run.finish()  # 二重に返さない
    again = slots.try_acquire()
    assert again is not None
    assert slots.try_acquire() is None


def test_slot_is_held_by_started_run_until_finish():
    slots = _InvokeSlots(1)
    run = slots.try_acquire()
    assert run is not None
    assert run.start() is True
    run.abandon()  # 走っている実行は枠を持ち続ける
    assert slots.try_acquire() is None
    run.finish()
    assert slots.try_acquire() is not None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"invoke_timeout": 0},
        {"invoke_timeout": -1},
        {"invoke_timeout": float("nan")},
        {"max_concurrent_invokes": 0},
    ],
)
def test_create_app_rejects_bad_limits(kwargs):
    app = WorkflowApp.from_toml(ONE_CALL_FLOW, adapters={"llm": FakeLLMAdapter()})
    with pytest.raises(ValueError):
        create_app(app, **kwargs)


# --- serve の起動：環境変数で締切と上限を変えられる ------------------------------

_POC = str(Path(__file__).resolve().parents[1] / "examples" / "poc.toml")


def _capture_create_app(monkeypatch) -> list[dict[str, Any]]:
    import gwr.serve

    seen: list[dict[str, Any]] = []
    real = gwr.serve.create_app

    def spy(workflow: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return real(workflow, **kwargs)

    monkeypatch.setattr(gwr.serve, "create_app", spy)
    fake = types.ModuleType("uvicorn")
    fake.run = lambda app, **kw: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "uvicorn", fake)
    monkeypatch.delenv("GWR_API_KEY", raising=False)
    return seen


def test_serve_reads_limits_from_env(monkeypatch):
    seen = _capture_create_app(monkeypatch)
    monkeypatch.setenv("GWR_INVOKE_TIMEOUT", "12.5")
    monkeypatch.setenv("GWR_MAX_CONCURRENT_INVOKES", "3")
    assert main(["serve", _POC]) == 0
    assert seen[0]["invoke_timeout"] == 12.5
    assert seen[0]["max_concurrent_invokes"] == 3


def test_serve_uses_defaults_when_env_is_empty(monkeypatch):
    seen = _capture_create_app(monkeypatch)
    monkeypatch.setenv("GWR_INVOKE_TIMEOUT", "")
    monkeypatch.delenv("GWR_MAX_CONCURRENT_INVOKES", raising=False)
    assert main(["serve", _POC]) == 0
    assert seen[0]["invoke_timeout"] == DEFAULT_INVOKE_TIMEOUT_SECONDS
    assert seen[0]["max_concurrent_invokes"] == DEFAULT_MAX_CONCURRENT_INVOKES
