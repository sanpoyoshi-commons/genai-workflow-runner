"""expr: CEL（比較・論理・len 等／禁止構文・タイムアウト・深さ）と JMESPath。"""

import pytest

from gwr.envelope import Envelope
from gwr.expr import (
    MAX_REFERENCE_LEN,
    ExprError,
    _compiled_jmespath,
    _referenced_slots_subset,
    compile_condition,
    compile_reference,
    evaluate,
    resolve,
)


def _env():
    env = Envelope()
    env.set("tables.summary", {"data": [{"部署": "A", "売上": 10}]})
    env.set("vars.n", 3)
    env.set("vars.flag", True)
    env.set("vars.name", "report.xlsx")
    return env


# --- JMESPath resolve ---------------------------------------------------
def test_resolve_existing_path():
    assert resolve("$.vars.n", _env()) == 3
    assert resolve('$.tables.summary.data[0]."売上"', _env()) == 10


def test_resolve_nonexistent_returns_none():
    assert resolve("$.vars.missing", _env()) is None


def test_resolve_array_projection():
    env = Envelope()
    env.set("tables.t", {"data": [{"x": 1}, {"x": 2}]})
    assert resolve("$.tables.t.data[*].x", env) == [1, 2]


def test_compile_reference_rejects_bad_jmespath():
    with pytest.raises(ExprError):
        compile_reference("$.[[[bad")


def _reference_of_length(n: int) -> str:
    """構文として正しく、長さがちょうど n 文字の参照式（`$.vars.x.a.a...`）。"""
    ref = "$.vars.x"
    ref += ".a" * ((n - len(ref)) // 2)
    if len(ref) < n:
        ref = ref[:-1] + "ab"
    assert len(ref) == n
    return ref


def test_resolve_rejects_reference_over_length_limit():
    with pytest.raises(ExprError, match="長すぎる"):
        resolve(_reference_of_length(MAX_REFERENCE_LEN + 1), _env())


def test_compile_reference_rejects_reference_over_length_limit():
    with pytest.raises(ExprError, match="長すぎる"):
        compile_reference(_reference_of_length(MAX_REFERENCE_LEN + 1))


def test_reference_at_length_limit_is_accepted():
    ref = _reference_of_length(MAX_REFERENCE_LEN)
    compile_reference(ref)
    assert resolve(ref, _env()) is None


def test_reference_over_length_limit_is_not_cached():
    # 数十 KB の参照。コンパイルより前に落とすので、キャッシュに何も残らない。
    ref = _reference_of_length(32 * 1024)
    before = _compiled_jmespath.cache_info()
    for call in (compile_reference, lambda r: resolve(r, _env())):
        with pytest.raises(ExprError):
            call(ref)
    after = _compiled_jmespath.cache_info()
    assert after.currsize == before.currsize
    assert after.misses == before.misses
    assert after.hits == before.hits


def test_reference_length_error_does_not_echo_the_reference():
    ref = _reference_of_length(32 * 1024)
    with pytest.raises(ExprError) as excinfo:
        compile_reference(ref)
    assert len(str(excinfo.value)) < 200


# --- CEL evaluate -------------------------------------------------------
def test_evaluate_comparison_and_logic():
    env = _env()
    assert evaluate("vars.n == 3", env) is True
    assert evaluate("vars.n > 5 || vars.flag", env) is True
    assert evaluate("vars.n > 5 && vars.flag", env) is False


def test_evaluate_len_function_with_dollar_root():
    env = _env()
    assert evaluate("len($.tables.summary.data) == 0", env) is False
    env.set("tables.summary", {"data": []})
    assert evaluate("len($.tables.summary.data) == 0", env) is True


def test_evaluate_string_helpers():
    assert evaluate('vars.name.endsWith(".xlsx")', _env()) is True


def test_evaluate_forbidden_function_rejected():
    with pytest.raises(ExprError):
        evaluate("__import__('os')", _env())
    with pytest.raises(ExprError):
        compile_condition("danger(vars.n)")


def test_evaluate_matches_rejected_redos_hardening():
    # matches は ReDoS の余地があるため許可リストから除外（startsWith/endsWith/contains で代替）。
    with pytest.raises(ExprError):
        compile_condition('vars.name.matches(".*")')


# --- パフォーマンス（deepcopy 廃止 / コンパイルキャッシュ / 参照スロット絞り込み） ----------
def test_resolve_returns_live_reference_no_copy():
    # 参照解決は内部データを deepcopy せず実体を返す（高速読み取り経路）。
    env = Envelope()
    env.set("tables.t", {"data": [{"x": 1}]})
    got = resolve("$.tables.t", env)
    assert got is env.raw()["tables"]["t"]


def test_compile_condition_is_cached():
    assert compile_condition("vars.n == 3") is compile_condition("vars.n == 3")


def test_referenced_slots_subset_excludes_unreferenced():
    data = {"vars": {"n": 1}, "tables": {"big": [1, 2, 3]}, "docs": {}}
    sub = _referenced_slots_subset("len($.vars) == 0", data)
    assert "vars" in sub and "tables" not in sub  # 参照されない tables は CEL 変換対象から除外


def test_evaluate_correct_with_unreferenced_big_slot():
    # 参照されない大スロットがあっても評価は正しい（絞り込みが正しさを壊さない）。
    env = Envelope()
    env.set("vars.docs", [])
    env.set("tables.big", {"data": [{"x": i} for i in range(5)]})
    assert evaluate("len($.vars.docs) == 0", env) is True


def test_evaluate_too_long_rejected():
    with pytest.raises(ExprError):
        evaluate("vars.n == " + "1" * 600, _env())


def test_evaluate_deep_nesting_rejected():
    expr = "(" * 40 + "vars.n" + ")" * 40 + " == 3"
    with pytest.raises(ExprError):
        evaluate(expr, _env())


def test_evaluate_non_bool_rejected():
    with pytest.raises(ExprError):
        evaluate("vars.n + 1", _env())


def test_compile_condition_rejects_uncompilable():
    with pytest.raises(ExprError):
        compile_condition("vars.n ==")


# --- 許可リストは構文木で判定する（2026-12-05 の決定） --------------------------
@pytest.mark.parametrize(
    "when",
    [
        "map (vars.n) == 1",
        "map\n(vars.n) == 1",
        "map//c\n(vars.n) == 1",
        'matches ("a", ".*")',
        'vars.name.matches (".*")',
        "[1].map (x, x) == [1]",
        "[1].map\n(x, x) == [1]",
        "[1].filter//c\n(x, x > 0) == [1]",
        "[1].all (x, x > 0)",
        "[1].exists (x, x > 0)",
        "[1].exists_one (x, x > 0)",
        ".danger (1)",
    ],
)
def test_forbidden_call_with_whitespace_or_comment_rejected(when):
    # 名前と "(" の間に空白・改行・コメントを挟んでも、呼び出しとして検出して拒否する。
    with pytest.raises(ExprError, match="禁止された関数呼び出し"):
        compile_condition(when)


@pytest.mark.parametrize(
    "when",
    [
        "size ($.vars.name) > 0",
        "len\n($.tables.summary.data) == 1",
        'vars.name.endsWith (".xlsx")',
        "int ( vars.n ) == 3",
    ],
)
def test_allowed_call_with_whitespace_passes(when):
    assert evaluate(when, _env()) is True


def test_identifier_named_like_macro_is_not_a_call():
    # 関数呼び出しでない識別子（map という名前の変数）は許可リストの対象外。
    env = Envelope()
    env.set("vars.map", 1)
    assert evaluate("vars.map == 1", env) is True


# --- タイムアウト後に残る評価スレッドの上限 ------------------------------------
class _BlockingProgram:
    def __init__(self, gate):
        self.gate = gate

    def evaluate(self, ctx):
        self.gate.wait(5)
        return True


def test_abandoned_eval_threads_are_capped(monkeypatch):
    import threading

    from gwr import expr

    gate = threading.Event()
    monkeypatch.setattr(expr, "EVAL_TIMEOUT_SEC", 0.05)
    monkeypatch.setattr(expr, "MAX_ABANDONED_EVALS", 2)
    monkeypatch.setattr(expr, "_abandoned", set())
    monkeypatch.setattr(expr, "compile_condition", lambda when: _BlockingProgram(gate))
    try:
        for _ in range(2):
            with pytest.raises(ExprError, match="タイムアウト"):
                expr.evaluate("vars.n == 3", _env())
        # 上限に達したら、新しい評価はスレッドを起こさず即座に拒否する。
        before = threading.active_count()
        with pytest.raises(ExprError, match="評価スレッドが上限"):
            expr.evaluate("vars.n == 3", _env())
        assert threading.active_count() == before
    finally:
        gate.set()
    for t in list(expr._abandoned):
        t.join(5)
    # 放置スレッドが終われば、また評価できる。
    monkeypatch.setattr(expr, "compile_condition", lambda when: _BlockingProgram(gate))
    assert expr.evaluate("vars.n == 3", _env()) is True


def test_call_node_without_name_is_rejected_fail_closed():
    # 呼び出し規則なのに名前の位置が識別子でない木は、判定不能として拒否する。
    from lark import Tree

    from gwr.expr import _called_names

    with pytest.raises(ExprError, match="判定できない"):
        _called_names(Tree("ident_arg", []))
