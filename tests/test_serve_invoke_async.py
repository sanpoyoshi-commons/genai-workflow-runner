"""serve: Idempotency-Key 付きの /invoke（202＋status_url）と、送り直しの重複除き。

呼び出し側は、同期の応答が締切までに得られないと、同じ入力・同じ Idempotency-Key で
送り直す。gwr は同じ実行を返し、実行を重ねない。長い実行の結果は status_url で読む。
"""

from __future__ import annotations

import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gwr.adapters.fakes import FakeLLMAdapter
from gwr.adapters.llm import LLMRequest, LLMResponse
from gwr.app import WorkflowApp
from gwr.cli import main
from gwr.invoke_jobs import InvokeJobs, inputs_digest, valid_idempotency_key
from gwr.serve import create_app

TIMEOUT = 0.2  # 同期で待つ締切（秒）
WAIT_LIMIT = 5.0  # テストが止まらないための安全弁（秒）
KEY = "a" * 64

ONE_CALL_FLOW = """version = "1"

[[inputs]]
key = "q"
type = "text"
required = false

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

LOOP_FLOW = ONE_CALL_FLOW.replace('out = "vars.msg"\n', 'out = "vars.msg"\nnext = "ask"\n')


class GatedLLM(FakeLLMAdapter):
    """gate が開くまで predict の中で止まる Fake。呼ばれた回数と重なりを数える。"""

    def __init__(self) -> None:
        super().__init__(output="答え")
        self.gate = threading.Event()
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def predict(self, request: LLMRequest) -> LLMResponse:
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            assert self.gate.wait(WAIT_LIMIT), "gate が開かなかった"
            return super().predict(request)
        finally:
            with self._lock:
                self.active -= 1


class SleepyLLM(FakeLLMAdapter):
    def predict(self, request: LLMRequest) -> LLMResponse:
        time.sleep(0.05)
        return super().predict(request)


def _client(flow: str, llm: Any, **kwargs: Any) -> TestClient:
    app = WorkflowApp.from_toml(flow, adapters={"llm": llm})
    kwargs.setdefault("invoke_timeout", TIMEOUT)
    return TestClient(create_app(app, **kwargs))


def _post(client: TestClient, key: str = KEY, inputs: dict[str, Any] | None = None, **kw: Any):
    return client.post(
        "/invoke", json={"inputs": inputs or {}}, headers={"Idempotency-Key": key, **kw}
    )


def _poll_until_done(client: TestClient, status_url: str, **headers: str) -> dict[str, Any]:
    end = time.monotonic() + WAIT_LIMIT
    while True:
        body = client.get(status_url, headers=headers).json()
        if body["status"] != "IN_PROGRESS":
            return body
        assert time.monotonic() < end, "終わらなかった"
        time.sleep(0.02)


def test_long_run_returns_202_and_result_is_read_from_status_url():
    llm = GatedLLM()
    client = _client(ONE_CALL_FLOW, llm)

    resp = _post(client)
    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "IN_PROGRESS"
    assert body["status_url"].startswith("/invoke/status/")
    assert body["request_id"]
    assert client.get(body["status_url"]).json() == {"status": "IN_PROGRESS"}

    llm.gate.set()
    done = _poll_until_done(client, body["status_url"])
    assert done["status"] == "COMPLETED"
    assert "答え" in str(done["outputs"])
    assert done["artifacts"] == []


def test_resend_with_same_key_does_not_start_another_run():
    llm = GatedLLM()
    client = _client(ONE_CALL_FLOW, llm)

    first = _post(client).json()
    for _ in range(3):  # 呼び出し側の送り直し
        again = _post(client)
        assert again.status_code == 202
        assert again.json()["status_url"] == first["status_url"]
        assert again.json()["request_id"] == first["request_id"]

    llm.gate.set()
    _poll_until_done(client, first["status_url"])
    assert len(llm.calls) == 1
    assert llm.max_active == 1


def test_resend_after_completion_returns_the_result():
    llm = GatedLLM()
    client = _client(ONE_CALL_FLOW, llm)
    first = _post(client).json()
    llm.gate.set()
    _poll_until_done(client, first["status_url"])

    again = _post(client)
    assert again.status_code == 200
    assert "答え" in str(again.json()["outputs"])
    assert len(llm.calls) == 1


def test_short_run_with_key_answers_synchronously():
    client = _client(ONE_CALL_FLOW, FakeLLMAdapter(output="答え"), invoke_timeout=WAIT_LIMIT)
    resp = _post(client)
    assert resp.status_code == 200
    assert "答え" in str(resp.json()["outputs"])


def test_same_key_with_different_inputs_is_409():
    llm = GatedLLM()
    client = _client(ONE_CALL_FLOW, llm)
    assert _post(client, inputs={"q": "一"}).status_code == 202
    assert _post(client, inputs={"q": "二"}).status_code == 409
    llm.gate.set()


def test_different_keys_are_different_runs():
    llm = GatedLLM()
    client = _client(ONE_CALL_FLOW, llm)
    a = _post(client, key="key-a").json()
    b = _post(client, key="key-b").json()
    assert a["status_url"] != b["status_url"]
    llm.gate.set()
    _poll_until_done(client, a["status_url"])
    _poll_until_done(client, b["status_url"])
    assert len(llm.calls) == 2


@pytest.mark.parametrize("key", ["", "a" * 129, "a;b", "a b", "a/b"])
def test_malformed_key_is_400(key):
    client = _client(ONE_CALL_FLOW, FakeLLMAdapter())
    assert _post(client, key=key).status_code == 400


def test_async_run_holds_a_slot_and_new_keys_get_503():
    llm = GatedLLM()
    client = _client(ONE_CALL_FLOW, llm, max_concurrent_invokes=1)
    first = _post(client, key="key-a").json()

    assert _post(client, key="key-b").status_code == 503
    assert client.post("/invoke", json={"inputs": {}}).status_code == 503
    # 走っている実行の送り直しは、枠を使わないので 202 のまま。
    assert _post(client, key="key-a").status_code == 202

    llm.gate.set()
    _poll_until_done(client, first["status_url"])
    _wait = time.monotonic() + WAIT_LIMIT
    while _post(client, key="key-c").status_code == 503:
        assert time.monotonic() < _wait
        time.sleep(0.02)


def test_async_run_stops_at_its_own_deadline():
    llm = SleepyLLM()
    client = _client(LOOP_FLOW, llm, async_invoke_timeout=0.4)
    first = _post(client).json()
    done = _poll_until_done(client, first["status_url"])
    assert done["status"] == "COMPLETED"
    assert done["error"]["reason"] == "RUN_DEADLINE_EXCEEDED"
    calls = len(llm.calls)
    time.sleep(0.2)
    assert len(llm.calls) == calls


def test_status_url_requires_api_key():
    llm = GatedLLM()
    client = _client(ONE_CALL_FLOW, llm, api_key="k")
    body = _post(client, **{"x-api-key": "k"}).json()
    assert client.get(body["status_url"]).status_code == 401
    assert client.get(body["status_url"], headers={"x-api-key": "bad"}).status_code == 401
    assert client.get(body["status_url"], headers={"x-api-key": "k"}).status_code == 200
    llm.gate.set()


def test_unknown_status_token_is_404():
    client = _client(ONE_CALL_FLOW, FakeLLMAdapter())
    assert client.get("/invoke/status/nope").status_code == 404


def test_request_without_key_keeps_synchronous_deadline():
    llm = GatedLLM()
    client = _client(ONE_CALL_FLOW, llm)
    resp = client.post("/invoke", json={"inputs": {}})
    assert resp.status_code == 200
    assert resp.json()["error"]["reason"] == "RUN_DEADLINE_EXCEEDED"
    llm.gate.set()


# --- 記録の保ち方 ---------------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _claim(jobs: InvokeJobs, key: str, digest: str = "d"):
    return jobs.claim(key, digest, lambda: object())


def test_finished_result_expires_after_ttl():
    clock = FakeClock()
    jobs = InvokeJobs(result_ttl=10, max_finished=5, clock=clock)
    _, job, _ = _claim(jobs, "k")
    assert job is not None
    jobs.finish(job, {"outputs": "x"})
    clock.now = 9.9
    assert jobs.by_token(job.token) is job
    clock.now = 10.0
    assert jobs.by_token(job.token) is None
    assert _claim(jobs, "k")[0] == "new"  # 消えた後の同じキーは新しい実行


def test_running_job_never_expires():
    clock = FakeClock()
    jobs = InvokeJobs(result_ttl=1, max_finished=1, clock=clock)
    _, job, _ = _claim(jobs, "k")
    assert job is not None
    clock.now = 1000
    assert jobs.by_token(job.token) is job


def test_oldest_finished_results_are_dropped_over_the_limit():
    clock = FakeClock()
    jobs = InvokeJobs(result_ttl=100, max_finished=2, clock=clock)
    finished = []
    for i in range(3):
        clock.now = float(i)
        _, job, _ = _claim(jobs, f"k{i}")
        assert job is not None
        jobs.finish(job, {"outputs": i})
        finished.append(job)
    assert jobs.by_token(finished[0].token) is None
    assert jobs.by_token(finished[1].token) is finished[1]
    assert jobs.by_token(finished[2].token) is finished[2]


def test_claim_reports_busy_without_recording():
    jobs = InvokeJobs(result_ttl=10, max_finished=5)
    assert jobs.claim("k", "d", lambda: None) == ("busy", None, None)
    assert _claim(jobs, "k")[0] == "new"


def test_inputs_digest_ignores_key_order():
    assert inputs_digest({"a": 1, "b": "二"}) == inputs_digest({"b": "二", "a": 1})
    assert inputs_digest({"a": 1}) != inputs_digest({"a": 2})


def test_key_format():
    assert valid_idempotency_key("0123abcd" * 8)
    assert valid_idempotency_key("job:1.2_3-4")
    assert not valid_idempotency_key("")


@pytest.mark.parametrize("kwargs", [{"result_ttl": 0}, {"max_finished": 0}])
def test_jobs_reject_bad_limits(kwargs):
    with pytest.raises(ValueError):
        InvokeJobs(**{"result_ttl": 1, "max_finished": 1, **kwargs})


def test_create_app_rejects_bad_async_timeout():
    app = WorkflowApp.from_toml(ONE_CALL_FLOW, adapters={"llm": FakeLLMAdapter()})
    with pytest.raises(ValueError):
        create_app(app, async_invoke_timeout=0)


# --- serve の起動：環境変数 ----------------------------------------------------

_POC = str(Path(__file__).resolve().parents[1] / "examples" / "poc.toml")


def test_serve_reads_async_settings_from_env(monkeypatch):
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
    monkeypatch.setenv("GWR_ASYNC_INVOKE_TIMEOUT", "120")
    monkeypatch.setenv("GWR_ASYNC_RESULT_TTL", "600")
    assert main(["serve", _POC]) == 0
    assert seen[0]["async_invoke_timeout"] == 120.0
    assert seen[0]["async_result_ttl"] == 600.0
