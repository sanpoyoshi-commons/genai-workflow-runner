"""ノード内の想定外の例外を、on_error と理由コード付きのエラー応答へ集約する。

固定する不変条件：

- ノードが `NodeError` / `DataError` 以外を投げても、`on_error = "skip"` / `"default"` が効く。
- `on_error = "fail"`（既定）では `RunnerError("NODE_FAILED")` になり、`invoke` は
  `{outputs, artifacts, error}` の形で返る（HTTP では 500 にならない）。
- `invoke` は Runner の外で起きた想定外の例外も `INTERNAL_ERROR` の応答にする。
- どの経路でも、例外のメッセージ（セル値を含みうる）を応答に載せない。
- `validate_text_safe` は型の崩れた TOML でも例外を投げず `ok=false` のレポートを返す。
"""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gwr.app import WorkflowApp
from gwr.contract import bind_inputs
from gwr.envelope import Envelope
from gwr.nodes.base import Node, NodeContext, NodeSignature
from gwr.registry import build_default_registry
from gwr.runner import Runner, RunnerError
from gwr.serve import create_app
from gwr.validate import report_to_dict, validate_text_safe

# 応答に出てはならない値（セル値・例外メッセージの代役）。
SECRET = "SECRET-CELL-VALUE-7f3a"


class UnexpectedNode(Node):
    """NodeError ではない例外を投げる（メッセージに値が入っている想定）。"""

    TYPE = "test.unexpected"

    @classmethod
    def signature(cls, step: dict[str, Any]) -> NodeSignature:
        return NodeSignature(inputs={"value": "scalar"}, outputs={"out": "scalar"})

    def run(
        self, inputs: dict[str, Any], config: dict[str, Any], ctx: NodeContext
    ) -> dict[str, Any]:
        raise ValueError(f"{SECRET} cannot be used")


def _registry() -> dict[str, Node]:
    reg = build_default_registry()
    reg[UnexpectedNode.TYPE] = UnexpectedNode()
    return reg


def _flow(on_error: str | None) -> str:
    on_error_line = f'on_error = "{on_error}"\ndefault = "fallback"\n' if on_error else ""
    return f"""
[[inputs]]
key = "q"
type = "text"

[[steps]]
id = "boom"
type = "test.unexpected"
in = {{ value = "$.vars.q" }}
out = "vars.answer"
{on_error_line}
[[outputs]]
key = "answer"
from = "$.vars.answer"
type = "text"
"""


# --- Runner._run_node の受け皿 -------------------------------------------
def test_runner_unexpected_exception_honours_default():
    steps = [
        {
            "id": "boom",
            "type": "test.unexpected",
            "on_error": "default",
            "default": "fallback",
            "out": "vars.answer",
        }
    ]
    env = Runner(_registry()).run(steps, Envelope())
    assert env.get("vars.answer") == "fallback"


def test_runner_unexpected_exception_honours_skip():
    steps = [{"id": "boom", "type": "test.unexpected", "on_error": "skip", "out": "vars.answer"}]
    env = Runner(_registry()).run(steps, Envelope())
    assert not env.has("vars.answer")


def test_runner_unexpected_exception_fails_with_reason_code_and_type_only():
    steps = [{"id": "boom", "type": "test.unexpected", "out": "vars.answer"}]
    with pytest.raises(RunnerError) as info:
        Runner(_registry()).run(steps, Envelope())
    err = info.value
    assert err.reason == "NODE_FAILED"
    assert err.step_id == "boom"
    assert err.detail == "ValueError"
    assert SECRET not in str(err)


# --- WorkflowApp.invoke の受け皿 -----------------------------------------
def test_invoke_unexpected_node_exception_returns_error_response():
    app = WorkflowApp.from_toml(_flow(None), registry=_registry())
    result = app.invoke({"q": "x"})
    assert result["error"]["reason"] == "NODE_FAILED"
    assert result["artifacts"] == []
    assert SECRET not in json.dumps(result, ensure_ascii=False)


def test_invoke_unexpected_node_exception_with_default_continues():
    app = WorkflowApp.from_toml(_flow("default"), registry=_registry())
    result = app.invoke({"q": "x"})
    assert "error" not in result
    assert result["outputs"] == "fallback"


def test_invoke_exception_outside_runner_returns_internal_error(monkeypatch):
    app = WorkflowApp.from_toml(_flow(None), registry=_registry())

    def explode(*_: Any, **__: Any) -> Any:
        raise KeyError(SECRET)

    monkeypatch.setattr(app.runner, "run", explode)
    result = app.invoke({"q": "x"})
    assert result["error"]["reason"] == "INTERNAL_ERROR"
    assert result["artifacts"] == []
    assert isinstance(result["outputs"], str) and result["outputs"]
    assert SECRET not in json.dumps(result, ensure_ascii=False)


def test_http_invoke_unexpected_exception_is_not_500():
    app = WorkflowApp.from_toml(_flow(None), registry=_registry())
    resp = TestClient(create_app(app)).post("/invoke", json={"inputs": {"q": "x"}})
    assert resp.status_code == 200
    assert resp.json()["error"]["reason"] == "NODE_FAILED"
    assert SECRET not in resp.text


# --- 経路1：制御文字を含むセル → file.write(xlsx) ------------------------
CELL_WITH_CONTROL = f"{SECRET}\x01"

XLSX_FLOW = """
[[inputs]]
key = "data"
type = "file"

[[steps]]
id = "load"
type = "file.load"
in = {{ file = "$.files.data" }}
out = "tables.raw"

[[steps]]
id = "write"
type = "file.write"
format = "xlsx"
name = "out.xlsx"
in = {{ table = "$.tables.raw" }}
out = "files.report"
{on_error}
[[outputs]]
key = "report"
from = "$.files.report"
type = "{out_type}"
"""


def _csv_request() -> dict[str, Any]:
    raw = f"name\n{CELL_WITH_CONTROL}\n".encode()
    content = base64.b64encode(raw).decode("ascii")
    return {"data": [{"key": "data", "files": [{"filename": "in.csv", "content": content}]}]}


def test_xlsx_illegal_character_with_default_falls_back():
    flow = XLSX_FLOW.format(on_error='on_error = "default"\ndefault = "fallback"', out_type="text")
    result = WorkflowApp.from_toml(flow).invoke(_csv_request())
    assert "error" not in result
    assert result["outputs"] == "fallback"


def test_xlsx_illegal_character_fail_returns_reason_without_cell_value():
    flow = XLSX_FLOW.format(on_error="", out_type="file")
    result = WorkflowApp.from_toml(flow).invoke(_csv_request())
    assert result["error"]["reason"] == "FILE_WRITE_ERROR"
    assert result["outputs"] == "ファイルを書き出せませんでした。"
    assert SECRET not in json.dumps(result, ensure_ascii=False)


def test_xlsx_illegal_character_node_error_detail_is_type_only():
    flow = XLSX_FLOW.format(on_error="", out_type="file")
    app = WorkflowApp.from_toml(flow)
    env = Envelope()
    bind_inputs(app.inputs, _csv_request(), env)
    with pytest.raises(RunnerError) as info:
        app.runner.run(app.steps, env, NodeContext())
    assert info.value.reason == "FILE_WRITE_ERROR"
    assert SECRET not in str(info.value)


# --- 経路2：型の崩れた TOML → flow.validate ------------------------------
MALFORMED = {
    "steps_is_string": 'steps = "x"',
    "steps_item_not_table": "steps = [1]",
    "id_is_array": '[[steps]]\nid = [1]\ntype = "file.load"',
    "inputs_is_string": 'inputs = "x"',
    "outputs_item_not_table": "outputs = [1]",
}


@pytest.mark.parametrize("name", sorted(MALFORMED))
def test_malformed_flow_is_a_report_not_an_exception(name):
    report = report_to_dict(validate_text_safe(MALFORMED[name]))
    assert report["ok"] is False
    assert [i["reason"] for i in report["issues"]] == ["SCHEMA_INVALID"]
    issue = report["issues"][0]
    assert issue["category"] == "static"
    assert issue["step_id"] is None
    # detail は例外の型名だけ（メッセージに値が入りうるため）。
    assert issue["detail"].isidentifier()


def test_contract_error_in_flow_is_a_report_not_an_exception():
    report = report_to_dict(validate_text_safe("[[inputs]]\nfoo = 1"))
    assert report["ok"] is False
    assert report["issues"][0]["reason"] == "SCHEMA_INVALID"
    assert report["issues"][0]["detail"] == "INPUT_MISSING_KEY"


def test_too_deeply_nested_toml_is_a_parse_error_report():
    depth = 2000
    report = report_to_dict(validate_text_safe("x = " + "[" * depth + "]" * depth))
    assert report["ok"] is False
    assert report["issues"][0]["reason"] == "TOML_PARSE_ERROR"
    assert report["issues"][0]["detail"] == "RecursionError"


VALIDATE_FLOW = """
[[inputs]]
key = "toml"
type = "textarea"

[[steps]]
id = "check"
type = "flow.validate"
in = { flow_toml = "$.vars.toml" }
out = "vars.report"

[[outputs]]
key = "report"
from = "$.vars.report"
type = "text"
"""


@pytest.mark.parametrize("text", ['steps = "x"', "[[steps]]\nid = [1]"])
def test_http_flow_validate_with_malformed_toml_returns_report(text):
    app = WorkflowApp.from_toml(VALIDATE_FLOW)
    resp = TestClient(create_app(app)).post("/invoke", json={"inputs": {"toml": text}})
    assert resp.status_code == 200
    data = resp.json()
    assert "error" not in data
    report = json.loads(data["outputs"])
    assert report["ok"] is False
    assert report["issues"][0]["reason"] == "SCHEMA_INVALID"
