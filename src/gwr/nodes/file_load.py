"""file.load — csv/xlsx を読み込んで TableRef を産出する（ローカル処理・外部に出ない）。

入力 `file` は inline（base64）の FileRef。format は明示 or 拡張子/mime から推定。
行数上限を超えたら NodeError（巨大ファイル保護）。
xlsx はパースする前に、解凍後サイズと、ワークシートが表にしたときの形（列数・セル数）を検査する。
"""

from __future__ import annotations

import base64
import binascii
import io
import re
import zipfile
from typing import Any, NoReturn
from xml.parsers import expat  # nosemgrep: python.lang.security.use-defused-xml.use-defused-xml

import pandas as pd

from gwr.nodes._frame import df_to_table_ref
from gwr.nodes.base import Node, NodeContext, NodeError, NodeSignature

DEFAULT_MAX_ROWS = 100_000
# xlsx(zip) の解凍後合計サイズ上限（zip-bomb 保護）。解凍前に中央ディレクトリの宣言サイズで判定。
DEFAULT_MAX_XLSX_UNCOMPRESSED = 200 * 1024 * 1024  # 200 MiB


# xlsx を表にしたときの列数・セル数（行×列）の上限。値が 1 つでも遠い列にあると、
# pandas はそこまでの全列を持つ長方形の表を作るため、数 KB のファイルでも巨大になる。
DEFAULT_MAX_XLSX_COLUMNS = 1_000
DEFAULT_MAX_XLSX_CELLS = 2_000_000

_SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_CELL_REF = re.compile(r"\$?([A-Za-z]{1,3})\$?(\d{1,9})")
_READ_CHUNK = 64 * 1024


class _NotWorksheet(Exception):
    """根要素がワークシートではない部品（読むのをやめる合図）。"""


class _DoctypeRejected(Exception):
    """DOCTYPE やエンティティ宣言を含む部品（正当な xlsx には無い）。"""


def _column_index(letters: str) -> int:
    index = 0
    for ch in letters.upper():
        index = index * 26 + (ord(ch) - ord("A") + 1)
    return index


# 標準の expat を直接使い、DOCTYPE・エンティティ宣言・外部エンティティ参照を見た時点で拒否する。
# 正当な xlsx の部品は DOCTYPE を持たないため、XXE とエンティティ増幅の入口はここで塞がる
# （import 行の nosemgrep の根拠）。
def _reject_doctype(*_args: Any) -> NoReturn:
    raise _DoctypeRejected


def _worksheet_shape(stream: Any) -> tuple[int, int] | None:
    """ワークシート XML を流し読みし、値を持つセルの最大行・最大列を返す。

    ワークシートでない部品は None。要素の木は作らず、開始・終了の通知だけで数える。
    書式だけで値のないセルは表の列にならないので数えない。r 属性の無い行・セルは
    直前の位置の次として数える（openpyxl と同じ解釈）。DOCTYPE・エンティティ宣言・
    外部エンティティ参照を見たら _DoctypeRejected を上げる。
    """
    state = {"root": False, "row": 0, "col": 0, "max_row": 0, "max_col": 0, "has_value": False}

    def start(name: str, attrs: dict[str, str]) -> None:
        if not state["root"]:
            if name != _SHEET_NS + "worksheet":
                raise _NotWorksheet
            state["root"] = True
            return
        if name == _SHEET_NS + "row":
            r = attrs.get("r")
            state["row"] = int(r) if r is not None else state["row"] + 1
            state["col"] = 0
        elif name == _SHEET_NS + "c":
            ref = attrs.get("r")
            if ref is None:
                state["col"] += 1
            else:
                m = _CELL_REF.fullmatch(ref)
                if m is None:
                    raise ValueError(f"bad cell reference {ref[:20]!r}")
                state["col"], state["row"] = _column_index(m.group(1)), int(m.group(2))
            state["has_value"] = False
        elif name in (_SHEET_NS + "v", _SHEET_NS + "is"):
            state["has_value"] = True

    def end(name: str) -> None:
        if name == _SHEET_NS + "c" and state["has_value"]:
            state["max_row"] = max(state["max_row"], state["row"])
            state["max_col"] = max(state["max_col"], state["col"])

    parser = expat.ParserCreate(namespace_separator="}")
    parser.StartDoctypeDeclHandler = _reject_doctype
    parser.EntityDeclHandler = _reject_doctype
    parser.ExternalEntityRefHandler = _reject_doctype
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        while chunk := stream.read(_READ_CHUNK):
            parser.Parse(chunk, False)
        parser.Parse(b"", True)
    except _NotWorksheet:
        return None
    return (state["max_row"], state["max_col"])


def _guard_xlsx(raw: bytes, config: dict[str, Any], max_rows: int) -> None:
    """xlsx をパースする前に大きさを検査し、超えたら XLSX_TOO_LARGE で止める。

    1. 解凍後の合計サイズ（中央ディレクトリの宣言値。解凍はしない）。zip-bomb 保護。
    2. 各ワークシートを表にしたときの列数と、セル数（最大行×最大列の長方形）。
       ワークシートは部品名ではなく XML の根要素で見分ける（名前を変えても逃れられない）。
       行数の超過は後段の ROW_LIMIT_EXCEEDED に任せ、セル数の見積もりでは読む行数
       （見出し 1 行＋max_rows+1 行）までしか数えない。
    """
    max_uncompressed = int(config.get("max_uncompressed_bytes", DEFAULT_MAX_XLSX_UNCOMPRESSED))
    max_columns = int(config.get("max_columns", DEFAULT_MAX_XLSX_COLUMNS))
    max_cells = int(config.get("max_cells", DEFAULT_MAX_XLSX_CELLS))
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            infos = zf.infolist()
            total = sum(info.file_size for info in infos)
            if total > max_uncompressed:
                raise NodeError("XLSX_TOO_LARGE", f"uncompressed {total} > {max_uncompressed}")
            for info in infos:
                if info.is_dir():
                    continue
                with zf.open(info) as stream:
                    try:
                        shape = _worksheet_shape(stream)
                    except _DoctypeRejected:
                        raise NodeError(
                            "FILE_PARSE_ERROR", f"xlsx: {info.filename}: DOCTYPE is not allowed"
                        ) from None
                    except expat.ExpatError:
                        # XML でない部品（画像など）。ワークシートなら後段のパースで落ちる。
                        continue
                if shape is None:
                    continue
                rows, cols = shape
                if cols > max_columns:
                    raise NodeError(
                        "XLSX_TOO_LARGE", f"{info.filename}: columns {cols} > {max_columns}"
                    )
                cells = min(rows, max_rows + 2) * cols
                if cells > max_cells:
                    raise NodeError(
                        "XLSX_TOO_LARGE", f"{info.filename}: cells {cells} > {max_cells}"
                    )
    except NodeError:
        raise
    except Exception as e:  # noqa: BLE001 — zip/XML の多様な例外をパース失敗に集約
        raise NodeError("FILE_PARSE_ERROR", f"xlsx: {e}") from e


def _detect_format(file_ref: dict[str, Any], explicit: str | None) -> str:
    if explicit:
        return explicit.lower()
    name = (file_ref.get("display_name") or "").lower()
    mime = (file_ref.get("mime") or "").lower()
    if name.endswith((".xlsx", ".xls")) or "spreadsheet" in mime or "excel" in mime:
        return "xlsx"
    if name.endswith(".csv") or "csv" in mime:
        return "csv"
    return "csv"


class FileLoadNode(Node):
    TYPE = "file.load"

    @classmethod
    def signature(cls, step: dict[str, Any]) -> NodeSignature:
        return NodeSignature(inputs={"file": "FileRef"}, outputs={"out": "TableRef"})

    def run(
        self, inputs: dict[str, Any], config: dict[str, Any], ctx: NodeContext
    ) -> dict[str, Any]:
        file_ref = inputs.get("file")
        if not isinstance(file_ref, dict) or "contents" not in file_ref:
            raise NodeError("FILE_MISSING", "input=file expected=FileRef")
        try:
            raw = base64.b64decode(file_ref["contents"], validate=True)
        except (binascii.Error, ValueError) as e:
            raise NodeError("FILE_DECODE_ERROR", str(e)) from e

        fmt = _detect_format(file_ref, config.get("format"))
        max_rows = int(config.get("max_rows", DEFAULT_MAX_ROWS))
        # xlsx の大きさの検査はパース前に実施
        # （下の広域 except で握り潰さず専用 reason で fail-closed）。
        if fmt == "xlsx":
            _guard_xlsx(raw, config, max_rows)
        buf = io.BytesIO(raw)
        try:
            if fmt == "xlsx":
                df = pd.read_excel(buf, engine="openpyxl", nrows=max_rows + 1)
            else:
                df = pd.read_csv(buf)
        except Exception as e:  # noqa: BLE001 — pandas/openpyxl の多様な例外を集約
            raise NodeError("FILE_PARSE_ERROR", f"{fmt}: {e}") from e

        if len(df) > max_rows:
            raise NodeError("ROW_LIMIT_EXCEEDED", f"{len(df)} > {max_rows}")

        return {"out": df_to_table_ref(df)}
