"""contract: inputs→源内OSS の UI JSON、conversation_history=hidden、outputs写像、検証。"""

import pytest

from gwr.contract import (
    ContractError,
    bind_inputs,
    bind_outputs,
    parse_inputs,
    parse_outputs,
    to_genai_ui_spec,
)
from gwr.envelope import Envelope, EnvelopePathError


def test_to_genai_ui_spec_all_eight_components():
    flow = {
        "inputs": [
            {"key": "q", "type": "text", "label": "質問", "required": True, "max_length": 100},
            {"key": "n", "type": "number", "label": "数", "min": 1, "max": 10, "default_value": 3},
            {"key": "memo", "type": "textarea", "label": "メモ"},
            {"key": "f", "type": "file", "label": "ファイル", "accept": "text/csv"},
            {"key": "s", "type": "select", "label": "選択", "items": ["a", "b"]},
            {"key": "c", "type": "checkbox", "label": "チェック", "items": ["x"]},
            {"key": "r", "type": "radio", "label": "ラジオ", "items": ["y"]},
            {"key": "h", "type": "hidden", "default_value": "z"},
        ]
    }
    spec = to_genai_ui_spec(parse_inputs(flow))
    assert spec["q"] == {"type": "text", "title": "質問", "required": True, "max_length": 100}
    assert spec["n"]["type"] == "number" and spec["n"]["default_value"] == 3
    assert spec["s"]["items"] == ["a", "b"]
    assert spec["h"] == {"type": "hidden", "default_value": "z"}  # title/required を付けない


def test_conversation_history_forced_hidden():
    flow = {"inputs": [{"key": "conversation_history", "type": "textarea", "label": "履歴"}]}
    specs = parse_inputs(flow)
    assert specs[0].type == "hidden"


def test_choice_without_items_rejected():
    with pytest.raises(ContractError) as ei:
        parse_inputs({"inputs": [{"key": "s", "type": "select", "label": "x"}]})
    assert ei.value.reason == "INPUT_MISSING_ITEMS"


def test_bind_inputs_scalar_file_and_required():
    flow = {
        "inputs": [
            {"key": "q", "type": "text", "required": True},
            {"key": "n", "type": "number"},
            {"key": "data", "type": "file", "required": True},
        ]
    }
    request = {
        "q": "hello",
        "n": "5",  # 数値は文字列で来ても数値化
        "data": [{"key": "data", "files": [{"filename": "x.csv", "content": "QQ=="}]}],
    }
    env = bind_inputs(parse_inputs(flow), request, Envelope())
    assert env.get("vars.q") == "hello"
    assert env.get("vars.n") == 5
    assert env.get("files.data")["display_name"] == "x.csv"
    assert env.get("files.data")["mime"] == "text/csv"
    assert env.get("files.data")["contents"] == "QQ=="


def test_bind_inputs_real_genai_files_bucket_form():
    # 源内OSS 本来の形：ファイルは inputs.files[] に集約され key で識別される
    flow = {
        "inputs": [
            {"key": "question", "type": "text"},
            {"key": "data", "type": "file", "required": True},
        ]
    }
    request = {
        "question": "集計して",
        "files": [
            {"key": "data", "files": [{"filename": "uriage.xlsx", "content": "UEsD"}]}
        ],
    }
    env = bind_inputs(parse_inputs(flow), request, Envelope())
    assert env.get("vars.question") == "集計して"
    assert env.get("files.data")["display_name"] == "uriage.xlsx"
    assert env.get("files.data")["contents"] == "UEsD"


def test_bind_inputs_files_bucket_missing_required_fails():
    flow = {"inputs": [{"key": "data", "type": "file", "required": True}]}
    # files バケットに別 key しか無い → data は欠落扱い
    request = {"files": [{"key": "other", "files": [{"filename": "x", "content": "QQ=="}]}]}
    with pytest.raises(ContractError) as ei:
        bind_inputs(parse_inputs(flow), request, Envelope())
    assert ei.value.reason == "REQUIRED_MISSING"


def test_bind_inputs_accepts_async_flat_file_form():
    # 非同期curl例の平坦形 {key, contents, filename} も受理する（受信両対応）
    flow = {"inputs": [{"key": "data", "type": "file", "required": True}]}
    request = {"data": [{"key": "data", "filename": "y.csv", "contents": "QkI="}]}
    env = bind_inputs(parse_inputs(flow), request, Envelope())
    assert env.get("files.data")["display_name"] == "y.csv"
    assert env.get("files.data")["contents"] == "QkI="
    assert env.get("files.data")["mime"] == "text/csv"


def test_bind_inputs_required_missing_fails_closed():
    flow = {"inputs": [{"key": "q", "type": "text", "required": True}]}
    with pytest.raises(ContractError) as ei:
        bind_inputs(parse_inputs(flow), {}, Envelope())
    assert ei.value.reason == "REQUIRED_MISSING"


def test_bind_inputs_number_range_and_checkbox():
    flow = {
        "inputs": [
            {"key": "n", "type": "number", "min": 1, "max": 3},
            {"key": "c", "type": "checkbox", "items": ["a", "b", "c"]},
        ]
    }
    with pytest.raises(ContractError) as ei:
        bind_inputs(parse_inputs(flow), {"n": 9}, Envelope())
    assert ei.value.reason == "ABOVE_MAX"

    env = bind_inputs(parse_inputs(flow), {"n": 2, "c": "a,c"}, Envelope())
    assert env.get("vars.c") == ["a", "c"]


def test_bind_inputs_default_value_applied_when_absent():
    flow = {"inputs": [{"key": "n", "type": "number", "default_value": 7}]}
    env = bind_inputs(parse_inputs(flow), {}, Envelope())
    assert env.get("vars.n") == 7


def test_bind_outputs_text_and_artifacts():
    flow = {
        "outputs": [
            {"key": "msg", "from": "$.vars.msg", "type": "text", "label": "メッセージ"},
            {"key": "report", "from": "$.files.report", "type": "file", "label": "結果"},
        ]
    }
    env = Envelope()
    env.set("vars.msg", "完了しました")
    env.set("files.report", {"display_name": "r.xlsx", "contents": "QkI=", "storage": "inline"})
    result = bind_outputs(parse_outputs(flow), env)
    assert "## メッセージ" in result["outputs"]
    assert "完了しました" in result["outputs"]
    # ファイル自身の display_name（拡張子つき）を優先
    assert result["artifacts"] == [{"display_name": "r.xlsx", "contents": "QkI="}]


def test_parse_outputs_missing_from_rejected():
    with pytest.raises(ContractError) as ei:
        parse_outputs({"outputs": [{"key": "x", "type": "text"}]})
    assert ei.value.reason == "OUTPUT_MISSING_FROM"


# --- 宣言された type と送られた値の型の照合（2026-12-05 の決定） -----------------
_TYPED_FLOW = {
    "inputs": [
        {"key": "t", "type": "textarea", "max_length": 10},
        {"key": "n", "type": "number", "min": 1, "max": 5},
        {"key": "s", "type": "select", "items": ["a", "b"]},
        {"key": "r", "type": "radio", "items": ["y", "z"]},
        {"key": "c", "type": "checkbox", "items": ["x", "y", "z"]},
        {"key": "h", "type": "hidden"},
    ]
}


def _bind_typed(request):
    return bind_inputs(parse_inputs(_TYPED_FLOW), request, Envelope())


@pytest.mark.parametrize("value", [["a" * 100], {"k": "a" * 100}, 12345678901, True])
def test_text_rejects_non_string_so_max_length_cannot_be_bypassed(value):
    with pytest.raises(ContractError) as ei:
        _bind_typed({"t": value})
    assert ei.value.reason == "INVALID_TYPE"
    assert ei.value.key == "t"


@pytest.mark.parametrize("value", ["NaN", "nan", "inf", "-Infinity", float("nan"), True, False])
def test_number_rejects_nan_inf_and_bool(value):
    with pytest.raises(ContractError) as ei:
        _bind_typed({"n": value})
    assert ei.value.reason == "NOT_NUMERIC"


@pytest.mark.parametrize("value", [[1], {"v": 1}, "abc"])
def test_number_rejects_containers(value):
    with pytest.raises(ContractError) as ei:
        _bind_typed({"n": value})
    assert ei.value.reason == "NOT_NUMERIC"


@pytest.mark.parametrize(("key", "value"), [("s", "evil"), ("r", "a"), ("s", "A")])
def test_select_and_radio_reject_values_outside_items(key, value):
    with pytest.raises(ContractError) as ei:
        _bind_typed({key: value})
    assert ei.value.reason == "NOT_IN_ITEMS"
    assert ei.value.key == key


@pytest.mark.parametrize(("key", "value"), [("s", ["a"]), ("r", {"v": "y"}), ("h", ["x"])])
def test_select_radio_hidden_reject_non_string(key, value):
    with pytest.raises(ContractError) as ei:
        _bind_typed({key: value})
    assert ei.value.reason == "INVALID_TYPE"


@pytest.mark.parametrize("value", ["x,evil", ["x", "evil"]])
def test_checkbox_rejects_values_outside_items(value):
    with pytest.raises(ContractError) as ei:
        _bind_typed({"c": value})
    assert ei.value.reason == "NOT_IN_ITEMS"


@pytest.mark.parametrize("value", [["x", 1], ["x", ["y"]], {"x": True}, 3])
def test_checkbox_rejects_non_string_elements(value):
    with pytest.raises(ContractError) as ei:
        _bind_typed({"c": value})
    assert ei.value.reason == "INVALID_TYPE"


def test_valid_values_still_bind_as_before():
    env = _bind_typed(
        {"t": "短い文", "n": "3", "s": "b", "r": "y", "c": ["x", "z"], "h": "ctx"}
    )
    assert env.get("vars.t") == "短い文"
    assert env.get("vars.n") == 3
    assert env.get("vars.s") == "b"
    assert env.get("vars.r") == "y"
    assert env.get("vars.c") == ["x", "z"]
    assert env.get("vars.h") == "ctx"
    env = _bind_typed({"n": 2.5, "c": "y,z"})
    assert env.get("vars.n") == 2.5
    assert env.get("vars.c") == ["y", "z"]


def test_optional_choice_inputs_accept_empty():
    """任意項目の空欄（空文字・空の選択）は従来どおり通す。"""
    env = _bind_typed({"s": "", "r": "", "c": "", "t": ""})
    assert env.get("vars.s") == ""
    assert env.get("vars.r") == ""
    assert env.get("vars.c") == []
    assert env.get("vars.t") == ""
    env = _bind_typed({"c": []})
    assert env.get("vars.c") == []


def test_choice_items_given_as_label_value_tables():
    flow = {
        "inputs": [
            {
                "key": "s",
                "type": "select",
                "items": [{"label": "甲", "value": "a"}, {"label": "乙", "value": "b"}],
            }
        ]
    }
    env = bind_inputs(parse_inputs(flow), {"s": "b"}, Envelope())
    assert env.get("vars.s") == "b"
    with pytest.raises(ContractError) as ei:
        bind_inputs(parse_inputs(flow), {"s": "甲"}, Envelope())
    assert ei.value.reason == "NOT_IN_ITEMS"


def test_choice_items_given_as_numbers_match_string_form():
    """TOML で items を数値で書いても、フォームから来る文字列と照合できる。"""
    flow = {"inputs": [{"key": "s", "type": "select", "items": [1, 2]}]}
    env = bind_inputs(parse_inputs(flow), {"s": "2"}, Envelope())
    assert env.get("vars.s") == "2"
    with pytest.raises(ContractError) as ei:
        bind_inputs(parse_inputs(flow), {"s": "3"}, Envelope())
    assert ei.value.reason == "NOT_IN_ITEMS"


def test_optional_null_is_treated_as_absent():
    """任意項目の null は送られていないのと同じ。束縛せず、型照合にも掛けない。"""
    env = _bind_typed({"t": None, "n": None, "s": None, "c": None, "h": None})
    for key in ("t", "n", "s", "c", "h"):
        with pytest.raises(EnvelopePathError):
            env.get(f"vars.{key}")


def test_optional_null_falls_back_to_default_value():
    """null は既定値で埋まる。既定値は items・範囲の外になりえないよう作成者が決めた値。"""
    flow = {
        "inputs": [
            {"key": "s", "type": "select", "items": ["a", "b"], "default_value": "b"},
            {"key": "n", "type": "number", "default_value": 3},
        ]
    }
    env = bind_inputs(parse_inputs(flow), {"s": None, "n": None}, Envelope())
    assert env.get("vars.s") == "b"
    assert env.get("vars.n") == 3


def test_required_null_is_required_missing():
    flow = {"inputs": [{"key": "t", "type": "text", "required": True}]}
    with pytest.raises(ContractError) as ei:
        bind_inputs(parse_inputs(flow), {"t": None}, Envelope())
    assert ei.value.reason == "REQUIRED_MISSING"
