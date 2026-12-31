"""serve: /invoke が源内OSS の Web プロトコル準拠で {outputs, artifacts} を返す（mock LLM）。"""

import asyncio
import base64
import io
import json
import threading
from pathlib import Path
from urllib.parse import unquote

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from gwr.adapters.fakes import FakeLLMAdapter
from gwr.app import WorkflowApp
from gwr.serve import create_app

POC_TOML = (Path(__file__).resolve().parents[1] / "examples" / "poc.toml").read_text("utf-8")
CONFIG_DEFAULTS = """
[answer_generation]
model_id = "mock-llm"
system_prompt = "要約"
"""


def _client():
    app = WorkflowApp.from_toml(
        POC_TOML,
        adapters={"llm": FakeLLMAdapter(output="要約しました。")},
        config_defaults=CONFIG_DEFAULTS,
    )
    return TestClient(create_app(app))


def _xlsx_b64(records):
    df = pd.DataFrame(records, columns=["部署", "売上"])
    buf = io.BytesIO()
    df.to_excel(buf, index=False, engine="openpyxl")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_invoke_returns_outputs_and_artifacts():
    client = _client()
    body = {
        "inputs": {
            "data": [
                {"key": "data", "files": [{"filename": "in.xlsx",
                                           "content": _xlsx_b64([{"部署": "A", "売上": 3}])}]}
            ]
        }
    }
    resp = client.post("/invoke", json=body)
    assert resp.status_code == 200
    data = resp.json()
    assert "要約しました。" in data["outputs"]
    assert len(data["artifacts"]) == 1
    assert data["artifacts"][0]["display_name"] == "summary.xlsx"


def test_invoke_missing_required_returns_user_error():
    resp = _client().post("/invoke", json={"inputs": {}})
    assert resp.status_code == 200
    data = resp.json()
    assert data["error"]["reason"] == "REQUIRED_MISSING"
    assert data["artifacts"] == []


def test_ui_spec_endpoint():
    resp = _client().get("/ui-spec")
    assert resp.status_code == 200
    assert resp.json()["data"]["type"] == "file"


def test_invoke_requires_api_key_when_configured():
    app = WorkflowApp.from_toml(
        POC_TOML,
        adapters={"llm": FakeLLMAdapter(output="x")},
        config_defaults=CONFIG_DEFAULTS,
    )
    client = TestClient(create_app(app, api_key="secret-key"))
    body = {"inputs": {"data": [{"key": "data", "files": [
        {"filename": "i.xlsx", "content": _xlsx_b64([{"部署": "A", "売上": 1}])}]}]}}

    # キー無し → 401
    assert client.post("/invoke", json=body).status_code == 401
    # 誤キー → 401
    assert client.post("/invoke", json=body, headers={"x-api-key": "wrong"}).status_code == 401
    # 正キー → 200
    ok = client.post("/invoke", json=body, headers={"x-api-key": "secret-key"})
    assert ok.status_code == 200
    assert "x" in ok.json()["outputs"]


def test_startup_validation_rejects_bad_flow():
    bad = """
version = "1"
[[steps]]
id = "x"
type = "no.such.node"
out = "vars.x"
"""
    app = WorkflowApp.from_toml(bad, adapters={})
    with pytest.raises(RuntimeError):
        create_app(app)


# --- 認証の入口と本文上限（2026-12-05 の決定） ---------------------------------


def _wf():
    return WorkflowApp.from_toml(
        POC_TOML,
        adapters={"llm": FakeLLMAdapter(output="x")},
        config_defaults=CONFIG_DEFAULTS,
    )


def test_empty_api_key_is_rejected_at_startup():
    with pytest.raises(ValueError):
        create_app(_wf(), api_key="")


def test_empty_header_does_not_match_configured_key():
    client = TestClient(create_app(_wf(), api_key="secret-key"))
    resp = client.post("/invoke", json={"inputs": {}}, headers={"x-api-key": ""})
    assert resp.status_code == 401


def test_auth_is_checked_before_body_is_parsed():
    # 本文が JSON として壊れていても、キーが無ければ 422 ではなく 401（本文を読む前に拒否）。
    client = TestClient(create_app(_wf(), api_key="secret-key"))
    resp = client.post(
        "/invoke", content=b"{not json", headers={"content-type": "application/json"}
    )
    assert resp.status_code == 401


def test_body_over_limit_is_rejected_by_content_length():
    client = TestClient(create_app(_wf(), api_key="k", max_body_bytes=100))
    resp = client.post(
        "/invoke", json={"inputs": {"t": "x" * 200}}, headers={"x-api-key": "k"}
    )
    assert resp.status_code == 413


def test_body_over_limit_is_rejected_when_streamed_without_length():
    client = TestClient(create_app(_wf(), api_key="k", max_body_bytes=100))

    def chunks():
        yield b'{"inputs": {"t": "'
        for _ in range(10):
            yield b"x" * 50
        yield b'"}}'

    resp = client.post(
        "/invoke",
        content=chunks(),
        headers={"x-api-key": "k", "content-type": "application/json"},
    )
    assert resp.status_code == 413


def test_body_within_limit_still_works():
    client = TestClient(create_app(_wf(), api_key="k", max_body_bytes=1024))
    resp = client.post("/invoke", json={"inputs": {}}, headers={"x-api-key": "k"})
    assert resp.status_code == 200
    assert resp.json()["error"]["reason"] == "REQUIRED_MISSING"


def test_healthz_and_ui_spec_stay_open_without_key():
    client = TestClient(create_app(_wf(), api_key="k"))
    assert client.get("/healthz").status_code == 200
    assert client.get("/ui-spec").status_code == 200


def test_invoke_rejects_non_string_for_text_input():
    toml = """
version = "1"

[[inputs]]
key = "q"
type = "textarea"
max_length = 10

[[steps]]
id = "echo"
type = "llm"
config_type = "answer_generation"
in = { question = "$.vars.q" }
out = "vars.answer"

[[outputs]]
key = "answer"
from = "$.vars.answer"
"""
    app = WorkflowApp.from_toml(
        toml, adapters={"llm": FakeLLMAdapter(output="x")}, config_defaults=CONFIG_DEFAULTS
    )
    resp = TestClient(create_app(app)).post(
        "/invoke", json={"inputs": {"q": ["a" * 1000]}}
    )
    assert resp.status_code == 200
    assert resp.json()["error"]["reason"] == "INVALID_TYPE"


# --- API キーの検査を通さない経路は、決めたものだけ -----------------------------

ONE_CALL_TOML = """
version = "1"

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


class _GatedLLM(FakeLLMAdapter):
    """gate が開くまで predict の中で止まる Fake。"""

    def __init__(self):
        super().__init__(output="answer")
        self.gate = threading.Event()

    def predict(self, request):
        assert self.gate.wait(5.0), "gate が開かなかった"
        return super().predict(request)


def _guarded(api_key="k", llm=None, **options):
    """アプリと、フローが走ったかどうかを calls で見られる LLM の Fake を返す。"""
    llm = llm or FakeLLMAdapter(output="answer")
    workflow = WorkflowApp.from_toml(ONE_CALL_TOML, adapters={"llm": llm})
    return create_app(workflow, api_key=api_key, **options), llm


def _request(app, method, raw_path, *, key=None, chunks=(b'{"inputs": {}}',), root_path="",
             headers=()):
    """ASGI の要求を直接渡し、(status, body) を返す。

    HTTP クライアントは送る前に経路を書き換えることがあるため使わない。scope の形は uvicorn に
    合わせる（path はパーセント復号した値で、root_path があればその後ろに付く）。
    """
    sent = []
    pending = list(chunks)
    all_headers = [(b"host", b"testserver"), (b"content-type", b"application/json"), *headers]
    if key is not None:
        all_headers.append((b"x-api-key", key.encode()))

    async def receive():
        if not pending:
            return {"type": "http.disconnect"}
        body = pending.pop(0)
        return {"type": "http.request", "body": body, "more_body": bool(pending)}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": root_path + unquote(raw_path),
        "raw_path": (root_path + raw_path).encode("ascii"),
        "query_string": b"",
        "root_path": root_path,
        "headers": all_headers,
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    asyncio.run(app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, body


@pytest.mark.parametrize(
    "raw_path",
    [
        "/invoke",
        "/invoke%0A",
        "/invoke%0D",
        "/invoke/",
        "/INVOKE",
        "//invoke",
        "/invoke/status",
        "/no-such-path",
        "/",
        "",
    ],
)
def test_post_without_key_is_rejected_on_every_spelling(raw_path):
    app, llm = _guarded()
    status, _ = _request(app, "POST", raw_path)
    assert (status, len(llm.calls)) == (401, 0)


def test_wrong_key_is_rejected_when_path_ends_with_newline():
    app, llm = _guarded()
    status, _ = _request(app, "POST", "/invoke%0A", key="wrong")
    assert (status, len(llm.calls)) == (401, 0)


@pytest.mark.parametrize("suffix", ["", "%0A", "/"])
def test_status_url_without_key_is_rejected_on_every_spelling(suffix):
    app, llm = _guarded(llm=_GatedLLM(), invoke_timeout=0.05)
    try:
        status, body = _request(
            app, "POST", "/invoke", key="k", headers=[(b"idempotency-key", b"a" * 64)]
        )
        assert status == 202
        status_url = json.loads(body)["status_url"]
        assert _request(app, "GET", status_url, key="k", chunks=(b"",))[0] == 200
        assert _request(app, "GET", status_url + suffix, chunks=(b"",))[0] == 401
    finally:
        llm.gate.set()


@pytest.mark.parametrize("raw_path", ["/invoke", "/invoke%0A"])
def test_invoke_under_root_path_requires_key(raw_path):
    app, llm = _guarded()
    status, _ = _request(app, "POST", raw_path, root_path="/prefix")
    assert (status, len(llm.calls)) == (401, 0)


def test_invoke_under_root_path_works_with_key():
    app, llm = _guarded()
    status, _ = _request(app, "POST", "/invoke", key="k", root_path="/prefix")
    assert (status, len(llm.calls)) == (200, 1)


OVERSIZED_CHUNKS = (b'{"inputs": {"q": "', b"x" * 200, b'"}}')


@pytest.mark.parametrize("raw_path", ["/invoke", "/invoke%0A"])
def test_content_length_over_limit_is_rejected_on_every_spelling(raw_path):
    app, llm = _guarded(max_body_bytes=100)
    length = str(sum(map(len, OVERSIZED_CHUNKS))).encode()
    status, _ = _request(
        app, "POST", raw_path, key="k", chunks=OVERSIZED_CHUNKS,
        headers=[(b"content-length", length)],
    )
    assert (status, len(llm.calls)) == (413, 0)


def test_streamed_body_over_limit_is_rejected():
    app, llm = _guarded(max_body_bytes=100)
    status, _ = _request(app, "POST", "/invoke", key="k", chunks=OVERSIZED_CHUNKS)
    assert (status, len(llm.calls)) == (413, 0)


def test_streamed_body_to_path_with_trailing_newline_is_never_read():
    # 末尾に改行の付いた経路は、どの経路にも一致しない。長さの申告が無い本文は、読まずに 404。
    app, llm = _guarded(max_body_bytes=100)
    reads = []

    async def counting(scope, receive, send):
        async def counted_receive():
            reads.append(1)
            return await receive()

        await app(scope, counted_receive, send)

    status, _ = _request(counting, "POST", "/invoke%0A", key="k", chunks=OVERSIZED_CHUNKS)
    assert (status, len(reads), len(llm.calls)) == (404, 0, 0)


def test_correct_key_still_runs_the_flow():
    app, llm = _guarded()
    status, body = _request(app, "POST", "/invoke", key="k")
    assert (status, len(llm.calls)) == (200, 1)
    assert "answer" in json.loads(body)["outputs"]


@pytest.mark.parametrize(
    "raw_path",
    ["/healthz", "/ui-spec", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"],
)
def test_open_paths_answer_without_key(raw_path):
    app, _ = _guarded()
    assert _request(app, "GET", raw_path, chunks=(b"",))[0] == 200


@pytest.mark.parametrize("raw_path", ["/healthz%0A", "/healthz/", "/docs/other", "/ui-spec%0A"])
def test_open_paths_are_matched_exactly(raw_path):
    app, _ = _guarded()
    assert _request(app, "GET", raw_path, chunks=(b"",))[0] == 401


def test_without_configured_key_requests_are_not_authenticated():
    app, llm = _guarded(api_key=None)
    assert _request(app, "POST", "/invoke")[0] == 200
    assert len(llm.calls) == 1
    assert _request(app, "GET", "/healthz", chunks=(b"",))[0] == 200
    assert _request(app, "POST", "/no-such-path")[0] == 404
