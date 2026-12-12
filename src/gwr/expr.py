"""expr — 参照解決（JMESPath）と条件評価（CEL）。

- resolve(path, env): "$.tables.raw" 形式の参照を JMESPath で解決して生値を返す。
- evaluate(when, env): CEL 式を bool 評価する。許可演算のみ。禁止構文・式長超過・
  タイムアウト・未登録関数呼び出しは ExprError。

CEL を用いることで Python レベルの import / 任意属性アクセス / eval は構造的に不可能
（CEL は登録済み関数しか呼べないサンドボックス）。`$.` 前置は envelope ルート参照規約。
"""

from __future__ import annotations

import threading
from functools import lru_cache
from typing import Any

import celpy
import jmespath
from celpy import celtypes, json_to_cel
from lark import Token, Tree

MAX_EXPR_LEN = 500
# 参照式（`$.` 前置の JMESPath）の長さ上限（`$.` を含む文字数）。2026-12-05 の決定。
# コンパイル結果は gwr の LRU と jmespath 自身のクラス共有キャッシュの両方に残り、
# 1 件の大きさは式の長さにほぼ比例する（2048 文字で数百 KB）。件数上限だけでは
# 信頼しないフローの長大な参照でメモリが膨らむため、コンパイルより前に長さで落とす。
MAX_REFERENCE_LEN = 2048
MAX_DEPTH = 32  # 括弧ネストの上限（再帰的構造の暴走防止）
EVAL_TIMEOUT_SEC = 2.0

# when 内で呼べる関数の許可リスト（これ以外の関数・メソッド呼び出しとマクロ
# map/filter/all/exists/exists_one は、構文木を見て静的に拒否）。
# `matches`（正規表現）は celpy が Python re で評価し ReDoS の余地があるため許可しない
# （評価は 2s ソフトタイムアウトのみ＝スレッド強制終了不可）。文字列判定は
# startsWith/endsWith/contains で代替。必要なら RE2 等の安全評価を入れてから再追加する。
ALLOWED_FUNCTIONS = frozenset(
    {
        "len",
        "size",
        "int",
        "double",
        "string",
        "bool",
        "has",
        "startsWith",
        "endsWith",
        "contains",
    }
)

# タイムアウトした評価スレッドは Python では強制終了できず、終わるまで CPU を使い続ける。
# 同時に残っている数がこの上限に達したら、新しい評価はスレッドを起こさず即座に拒否する
# （重い式を繰り返し評価させて CPU を食い潰されるのを防ぐ）。
MAX_ABANDONED_EVALS = 4
_abandoned: set[threading.Thread] = set()
_abandoned_lock = threading.Lock()


class ExprError(Exception):
    """参照／式評価の失敗（fail-closed 用）。"""


# --- 参照解決（JMESPath） -----------------------------------------------
def _to_jmespath(path: str) -> str:
    if path.startswith("$."):
        return path[2:]
    if path == "$":
        return "@"
    return path


def _env_data(env: Any) -> Any:
    """式評価用の読み取りデータ。Envelope は raw()（非deepcopyの読み取りビュー）を使い
    全体 deepcopy を回避（非破壊読み取りのみ・ノードは入力を変更しない前提）。dict は素通し。"""
    if hasattr(env, "raw"):
        return env.raw()
    if hasattr(env, "to_dict"):
        return env.to_dict()
    return env


@lru_cache(maxsize=512)
def _compiled_jmespath(jpath: str) -> Any:
    """JMESPath をコンパイルしてキャッシュ（同一参照式の再コンパイルを避ける）。"""
    return jmespath.compile(jpath)


def _check_reference_length(path: str) -> None:
    """参照式の長さ上限。キャッシュに触れる前に判定する（式そのものはメッセージに出さない）。"""
    if len(path) > MAX_REFERENCE_LEN:
        raise ExprError(f"参照式が長すぎる（{len(path)} 文字 > {MAX_REFERENCE_LEN}）")


def resolve(path: str, env: Any) -> Any:
    """env（Envelope or dict）から path を JMESPath で解決して返す。"""
    _check_reference_length(path)
    data = _env_data(env)
    try:
        compiled = _compiled_jmespath(_to_jmespath(path))
    except Exception as e:  # JMESPath 構文エラー
        raise ExprError(f"不正な参照式: {path!r}: {e}") from e
    return compiled.search(data)


def compile_reference(path: str) -> None:
    """参照式が JMESPath としてコンパイル可能かだけ検査（静的検証用）。"""
    _check_reference_length(path)
    try:
        _compiled_jmespath(_to_jmespath(path))
    except Exception as e:
        raise ExprError(f"不正な参照式: {path!r}: {e}") from e


# --- 条件評価（CEL） -----------------------------------------------------
def _cel_len(item: Any) -> celtypes.IntType:
    return celtypes.IntType(len(item))


_CUSTOM_FUNCS = {"len": _cel_len}


# 関数・メソッド呼び出しを表す構文木の規則と、その中で呼び出し名（IDENT）が来る子の位置。
#   ident_arg      : name(...)
#   dot_ident_arg  : .name(...)
#   member_dot_arg : x.name(...)   ← map/filter/all/exists/exists_one のマクロもこの形
_CALL_RULES = {"ident_arg": 0, "dot_ident_arg": 0, "member_dot_arg": 1}


def _called_names(tree: Tree) -> set[str]:
    """CEL の構文木から、呼び出される関数・メソッド・マクロの名前を集める。

    字句ではなく構文で判定するため、名前と "(" の間の空白・改行・コメントに左右されない。
    呼び出し規則なのに名前の位置が IDENT でなければ、判定不能として拒否する（fail-closed）。
    """
    names: set[str] = set()
    for node in tree.iter_subtrees():
        idx = _CALL_RULES.get(str(node.data))
        if idx is None:
            continue
        child = node.children[idx] if len(node.children) > idx else None
        if not isinstance(child, Token) or child.type != "IDENT":
            raise ExprError(f"関数呼び出しの形を判定できない: {node.data}")
        names.add(str(child))
    return names


def _max_paren_depth(src: str) -> int:
    depth = max_depth = 0
    for ch in src:
        if ch == "(":
            depth += 1
            max_depth = max(max_depth, depth)
        elif ch == ")":
            depth -= 1
    return max_depth


def _preprocess(src: str) -> str:
    """`$.` ルート前置を CEL のドット参照へ変換（"$.a.b" -> "a.b"）。"""
    return src.replace("$.", "")


def _static_checks(src: str) -> str:
    if len(src) > MAX_EXPR_LEN:
        raise ExprError(f"式が長すぎる（>{MAX_EXPR_LEN}）")
    pre = _preprocess(src)
    if _max_paren_depth(pre) > MAX_DEPTH:
        raise ExprError(f"ネストが深すぎる（>{MAX_DEPTH}）")
    return pre


def _check_calls(tree: Tree) -> None:
    bad = _called_names(tree) - ALLOWED_FUNCTIONS
    if bad:
        raise ExprError(f"禁止された関数呼び出し: {sorted(bad)}")


@lru_cache(maxsize=512)
def compile_condition(when: str) -> celpy.Runner:
    """when の CEL をコンパイルして Runner を返す（評価せずコンパイル検証）。同一式はキャッシュ。

    返す program は文脈非依存（program.evaluate(ctx) で都度評価）なので使い回せる。
    不正式（_static_checks/compile が ExprError）は lru_cache に載らず毎回再検査される。
    """
    pre = _static_checks(when)
    env = celpy.Environment()
    try:
        ast = env.compile(pre)
    except Exception as e:  # celpy.CELParseError 等
        raise ExprError(f"CEL コンパイル失敗: {when!r}: {e}") from e
    _check_calls(ast)
    return env.program(ast, functions=_CUSTOM_FUNCS)  # type: ignore[arg-type]


def _referenced_slots_subset(when: str, data: Any) -> Any:
    """when が参照する top-level キーだけを抜き出す（json_to_cel に Envelope 全体＝大テーブル等を
    渡さないための絞り込み）。参照されるルートは式中に語として必ず現れるため、部分文字列一致で
    取りこぼさない（過剰包含は安全＝余分なスロットを変換するだけ）。"""
    if not isinstance(data, dict):
        return data
    pre = _preprocess(when)
    return {k: v for k, v in data.items() if k in pre}


def evaluate(when: str, env: Any) -> bool:
    """when を bool 評価。許可演算のみ・タイムアウト付き。"""
    program = compile_condition(when)
    data = _env_data(env)
    ctx = json_to_cel(_referenced_slots_subset(when, data))

    with _abandoned_lock:
        _abandoned.difference_update([t for t in _abandoned if not t.is_alive()])
        if len(_abandoned) >= MAX_ABANDONED_EVALS:
            raise ExprError(
                f"タイムアウトした評価スレッドが上限（{MAX_ABANDONED_EVALS}）に達しているため"
                f"評価しない: {when!r}"
            )

    result_box: dict[str, Any] = {}

    def _run() -> None:
        try:
            result_box["value"] = program.evaluate(ctx)  # type: ignore[arg-type]
        except Exception as e:  # noqa: BLE001 — CELEvalError 含む
            result_box["error"] = e

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(EVAL_TIMEOUT_SEC)
    if t.is_alive():
        with _abandoned_lock:
            _abandoned.add(t)
        raise ExprError(f"式評価タイムアウト（>{EVAL_TIMEOUT_SEC}s）: {when!r}")
    if "error" in result_box:
        raise ExprError(f"式評価エラー: {when!r}: {result_box['error']}")

    value = result_box.get("value")
    if not isinstance(value, (bool, celtypes.BoolType)):
        raise ExprError(f"条件式が bool を返さない: {when!r} -> {value!r}")
    return bool(value)
