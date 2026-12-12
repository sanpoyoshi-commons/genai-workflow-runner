"""file.load / file.transform / file.write のノード単体テスト（決定論）。"""

import base64
import io

import pandas as pd
import pytest

from gwr.nodes._frame import sanitize_cell
from gwr.nodes.base import NodeContext, NodeError
from gwr.nodes.file_load import FileLoadNode
from gwr.nodes.file_transform import FileTransformNode
from gwr.nodes.file_write import FileWriteNode

CTX = NodeContext()


def _csv_file_ref(text: str, name="data.csv"):
    contents = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return {"display_name": name, "mime": "text/csv", "storage": "inline", "contents": contents}


def _xlsx_file_ref(df: pd.DataFrame, name="data.xlsx"):
    buf = io.BytesIO()
    df.to_excel(buf, index=False, engine="openpyxl")
    contents = base64.b64encode(buf.getvalue()).decode("ascii")
    return {"display_name": name, "storage": "inline", "contents": contents}


# --- file.load ----------------------------------------------------------
def test_load_csv_to_table_ref():
    ref = _csv_file_ref("部署,売上\nA,10\nB,20\n")
    out = FileLoadNode().run({"file": ref}, {}, CTX)["out"]
    assert out["columns"] == ["部署", "売上"]
    assert out["row_count"] == 2
    assert out["data"] == [{"部署": "A", "売上": 10}, {"部署": "B", "売上": 20}]
    assert out["dtypes"]["売上"].startswith("int")


def test_load_xlsx_to_table_ref():
    df = pd.DataFrame({"部署": ["A", "B"], "売上": [10, 20]})
    out = FileLoadNode().run({"file": _xlsx_file_ref(df)}, {}, CTX)["out"]
    assert out["columns"] == ["部署", "売上"]
    assert out["row_count"] == 2


def test_load_empty_csv_is_zero_rows():
    ref = _csv_file_ref("部署,売上\n")
    out = FileLoadNode().run({"file": ref}, {}, CTX)["out"]
    assert out["row_count"] == 0
    assert out["data"] == []


def test_load_row_limit_exceeded():
    ref = _csv_file_ref("x\n" + "\n".join(str(i) for i in range(5)) + "\n")
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": ref}, {"max_rows": 2}, CTX)
    assert ei.value.reason == "ROW_LIMIT_EXCEEDED"


def test_load_xlsx_uncompressed_limit_exceeded():
    # zip-bomb 保護：解凍後合計サイズ上限を超えたら解凍前に XLSX_TOO_LARGE で fail-closed。
    df = pd.DataFrame({"a": [1, 2, 3]})
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": _xlsx_file_ref(df)}, {"max_uncompressed_bytes": 1}, CTX)
    assert ei.value.reason == "XLSX_TOO_LARGE"


def _sparse_xlsx_ref(
    rows: int, column: int, *, strip_refs: bool = False, styled_only=False, fill=False
):
    """各行の `column` 列目にだけ値を置いた xlsx（小さいが、読むと横に広い表になる）。"""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    for r in range(1, rows + 1):
        cell = ws.cell(row=r, column=column)
        if fill:
            for c in range(1, column + 1):
                ws.cell(row=r, column=c, value=f"h{c}" if r == 1 else c)
        elif styled_only:
            cell.font = Font(bold=True)
        else:
            cell.value = "h" if r == 1 else r
    if styled_only:
        ws.cell(row=1, column=1, value="h")
    buf = io.BytesIO()
    wb.save(buf)
    raw = buf.getvalue()
    if strip_refs:
        # セル参照 r を持たない（列は出現順で決まる）ワークシートに書き換える。
        import re
        import zipfile

        src = zipfile.ZipFile(io.BytesIO(raw))
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
            for info in src.infolist():
                data = src.read(info)
                if info.filename == "xl/worksheets/sheet1.xml":
                    data = re.sub(rb'(<c[^>]*?) r="[A-Z]+\d+"', rb"\1", data)
                dst.writestr(info, data)
        raw = out.getvalue()
    contents = base64.b64encode(raw).decode("ascii")
    return {"display_name": "wide.xlsx", "storage": "inline", "contents": contents}


def test_load_xlsx_last_column_cells_rejected_before_parse(mocker):
    # 各行の XFD 列（16384 列目）に 1 セルだけ置いた小さな xlsx は、読むと 16384 列の表になる。
    # パースする前に列数上限で XLSX_TOO_LARGE として止める（pandas まで行かない）。
    ref = _sparse_xlsx_ref(40, 16384)
    spy = mocker.spy(pd, "read_excel")
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": ref}, {}, CTX)
    assert ei.value.reason == "XLSX_TOO_LARGE"
    assert spy.call_count == 0


def test_load_xlsx_same_rows_in_column_a_passes():
    out = FileLoadNode().run({"file": _sparse_xlsx_ref(40, 1)}, {}, CTX)["out"]
    assert out["columns"] == ["h"]
    assert out["row_count"] == 39


def test_load_xlsx_styled_empty_cells_do_not_count():
    # 書式だけで値のないセルは表の列にならないので、上限の判定に数えない。
    out = FileLoadNode().run({"file": _sparse_xlsx_ref(20, 16384, styled_only=True)}, {}, CTX)
    assert out["out"]["columns"] == ["h"]


def test_load_xlsx_max_columns_configurable():
    ref = _sparse_xlsx_ref(20, 30)
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": ref}, {"max_columns": 20}, CTX)
    assert ei.value.reason == "XLSX_TOO_LARGE"
    out = FileLoadNode().run({"file": ref}, {"max_columns": 30}, CTX)["out"]
    assert len(out["columns"]) == 30


def test_load_xlsx_max_cells_configurable():
    # 20 行 × 30 列 = 600 セルの表になる（値は 20 個でも、表は長方形に埋まる）。
    ref = _sparse_xlsx_ref(20, 30)
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": ref}, {"max_cells": 599}, CTX)
    assert ei.value.reason == "XLSX_TOO_LARGE"
    out = FileLoadNode().run({"file": ref}, {"max_cells": 600}, CTX)["out"]
    assert out["row_count"] == 19


def test_load_xlsx_cells_without_refs_are_counted_by_position():
    # r 属性が無いセルも、行の中の出現順で列を数える（参照を消して上限を逃れられない）。
    ref = _sparse_xlsx_ref(20, 30, strip_refs=True, fill=True)
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": ref}, {"max_columns": 20}, CTX)
    assert ei.value.reason == "XLSX_TOO_LARGE"
    out = FileLoadNode().run({"file": ref}, {"max_columns": 30}, CTX)["out"]
    assert len(out["columns"]) == 30


def test_load_xlsx_rows_over_limit_report_row_limit(mocker):
    # 行数の超過は従来どおり ROW_LIMIT_EXCEEDED。pandas には max_rows+1 行までしか読ませない。
    spy = mocker.spy(pd, "read_excel")
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": _sparse_xlsx_ref(40, 1)}, {"max_rows": 5}, CTX)
    assert ei.value.reason == "ROW_LIMIT_EXCEEDED"
    assert spy.call_args.kwargs["nrows"] == 6


def test_load_xlsx_broken_worksheet_xml_is_parse_error():
    import zipfile

    src = zipfile.ZipFile(io.BytesIO(base64.b64decode(_sparse_xlsx_ref(3, 1)["contents"])))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b"</sheetData>", b"<c r='A9'>")
            dst.writestr(info, data)
    ref = {"display_name": "b.xlsx", "contents": base64.b64encode(out.getvalue()).decode()}
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": ref}, {}, CTX)
    assert ei.value.reason == "FILE_PARSE_ERROR"


def _rewrite_xlsx(ref, sheet_fn, extra=None):
    """xlsx の sheet1.xml を書き換え、任意で部品を足した FileRef を返す。"""
    import zipfile

    src = zipfile.ZipFile(io.BytesIO(base64.b64decode(ref["contents"])))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as dst:
        for name, data in (extra or {}).items():
            dst.writestr(name, data)
        for info in src.infolist():
            data = src.read(info)
            if info.filename == "xl/worksheets/sheet1.xml":
                data = sheet_fn(data)
            dst.writestr(info, data)
    return {"display_name": "r.xlsx", "contents": base64.b64encode(out.getvalue()).decode()}


def test_load_xlsx_bad_cell_reference_is_parse_error():
    ref = _rewrite_xlsx(_sparse_xlsx_ref(3, 1), lambda d: d.replace(b'r="A2"', b'r="A-2"'))
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": ref}, {}, CTX)
    assert ei.value.reason == "FILE_PARSE_ERROR"


def test_load_xlsx_not_a_zip_is_parse_error():
    ref = {"display_name": "x.xlsx", "contents": base64.b64encode(b"not a zip").decode()}
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": ref}, {}, CTX)
    assert ei.value.reason == "FILE_PARSE_ERROR"


def test_load_xlsx_non_xml_parts_and_rows_without_refs():
    # 画像などの XML でない部品は読み飛ばす。r 属性の無い行は直前の行の次として数える。
    ref = _rewrite_xlsx(
        _sparse_xlsx_ref(20, 30, fill=True),
        lambda d: d.replace(b'<row r="', b'<row x="'),
        extra={"xl/media/image1.png": b"\x89PNG\r\n\x1a\n" + b"\0" * 16, "xl/empty/": b""},
    )
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": ref}, {"max_cells": 599}, CTX)
    assert ei.value.reason == "XLSX_TOO_LARGE"


def test_load_bad_base64_rejected():
    bad = {"display_name": "x.csv", "contents": "!!!notbase64!!!"}
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": bad}, {}, CTX)
    assert ei.value.reason == "FILE_DECODE_ERROR"


def test_load_missing_file_rejected():
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": "not a fileref"}, {}, CTX)
    assert ei.value.reason == "FILE_MISSING"


# --- file.transform -----------------------------------------------------
def _table(records, columns):
    df = pd.DataFrame(records, columns=columns)
    from gwr.nodes._frame import df_to_table_ref

    return df_to_table_ref(df)


def test_transform_groupby_sum_deterministic():
    table = _table(
        [{"部署": "B", "売上": 5}, {"部署": "A", "売上": 10}, {"部署": "A", "売上": 3}],
        ["部署", "売上"],
    )
    ops = [{"op": "groupby", "by": ["部署"], "agg": {"売上": "sum"}}]
    out = FileTransformNode().run({"table": table}, {"ops": ops}, CTX)["out"]
    # key ソートで A,B の順＝決定論
    assert out["data"] == [{"部署": "A", "売上": 13}, {"部署": "B", "売上": 5}]


def test_transform_filter_sort_select():
    table = _table(
        [{"k": "a", "v": 3}, {"k": "b", "v": 1}, {"k": "c", "v": 2}], ["k", "v"]
    )
    ops = [
        {"op": "filter", "column": "v", "ge": 2},
        {"op": "sort", "by": ["v"], "ascending": True},
        {"op": "select", "columns": ["k"]},
    ]
    out = FileTransformNode().run({"table": table}, {"ops": ops}, CTX)["out"]
    assert out["data"] == [{"k": "c"}, {"k": "a"}]


def test_transform_unknown_op_rejected():
    table = _table([{"k": "a"}], ["k"])
    with pytest.raises(NodeError) as ei:
        FileTransformNode().run({"table": table}, {"ops": [{"op": "nope"}]}, CTX)
    assert ei.value.reason == "UNKNOWN_OP"


def test_transform_sanitize_op_escapes_formula():
    table = _table([{"name": "=SUM(A1)"}, {"name": "ok"}], ["name"])
    out = FileTransformNode().run({"table": table}, {"ops": [{"op": "sanitize"}]}, CTX)["out"]
    assert out["data"] == [{"name": "'=SUM(A1)"}, {"name": "ok"}]


# --- file.write ---------------------------------------------------------
def test_write_csv_artifact_roundtrip():
    table = _table([{"部署": "A", "売上": 10}], ["部署", "売上"])
    out = FileWriteNode().run({"table": table}, {"format": "csv", "name": "r.csv"}, CTX)["out"]
    assert out["display_name"] == "r.csv"
    assert out["mime"] == "text/csv"
    decoded = base64.b64decode(out["contents"]).decode("utf-8")
    assert "部署,売上" in decoded
    assert "A,10" in decoded


def test_write_xlsx_artifact_readable():
    table = _table([{"部署": "A", "売上": 10}], ["部署", "売上"])
    out = FileWriteNode().run({"table": table}, {"format": "xlsx"}, CTX)["out"]
    raw = base64.b64decode(out["contents"])
    df = pd.read_excel(io.BytesIO(raw), engine="openpyxl")
    assert list(df.columns) == ["部署", "売上"]
    assert df.iloc[0]["売上"] == 10


def test_write_sanitizes_formula_injection():
    table = _table([{"name": "=cmd"}], ["name"])
    out = FileWriteNode().run({"table": table}, {"format": "csv"}, CTX)["out"]
    decoded = base64.b64decode(out["contents"]).decode("utf-8")
    assert "'=cmd" in decoded  # 先頭 = が無害化される


def test_write_unsupported_format_rejected():
    table = _table([{"k": "a"}], ["k"])
    with pytest.raises(NodeError) as ei:
        FileWriteNode().run({"table": table}, {"format": "pdf"}, CTX)
    assert ei.value.reason == "UNSUPPORTED_FORMAT"


def test_sanitize_cell_unit():
    assert sanitize_cell("=1+1") == "'=1+1"
    assert sanitize_cell("+x") == "'+x"
    assert sanitize_cell("normal") == "normal"
    assert sanitize_cell(5) == 5


# --- file.write format="text"（scalar → FileRef） -----------------------
def test_write_text_artifact_roundtrip():
    text = 'version = "1"\n# 日本語コメント\n'
    out = FileWriteNode().run(
        {"text": text}, {"format": "text", "name": "flow.toml"}, CTX
    )["out"]
    assert out["display_name"] == "flow.toml"
    assert out["mime"] == "text/plain"
    assert base64.b64decode(out["contents"]).decode("utf-8") == text


def test_write_text_signature_takes_scalar_not_table():
    assert FileWriteNode.signature({"format": "text"}).inputs == {"text": "scalar"}
    assert FileWriteNode.signature({"format": "csv"}).inputs == {"table": "TableRef"}
    assert FileWriteNode.signature({}).inputs == {"table": "TableRef"}


def test_write_text_default_name():
    out = FileWriteNode().run({"text": "x"}, {"format": "text"}, CTX)["out"]
    assert out["display_name"] == "output.txt"


def test_write_text_requires_a_string():
    with pytest.raises(NodeError) as excinfo:
        FileWriteNode().run({"text": {"not": "a string"}}, {"format": "text"}, CTX)
    assert excinfo.value.reason == "TEXT_MISSING"


def test_write_text_does_not_sanitize_spreadsheet_formulas():
    """text は表計算で開くものではないので無害化しない（TOML の = が壊れない）。"""
    text = '=SUM(A1:A2)\nkey = "value"\n'
    out = FileWriteNode().run({"text": text}, {"format": "text"}, CTX)["out"]
    assert base64.b64decode(out["contents"]).decode("utf-8") == text


def test_write_table_formats_still_sanitize():
    """csv/xlsx 側の数式インジェクション無害化は従来どおり効く。"""
    table = _table([{"a": "=SUM(1)"}], ["a"])
    out = FileWriteNode().run({"table": table}, {"format": "csv"}, CTX)["out"]
    assert "'=SUM(1)" in base64.b64decode(out["contents"]).decode("utf-8")


def test_write_unsupported_format_is_refused():
    with pytest.raises(NodeError) as excinfo:
        FileWriteNode().run({"text": "x"}, {"format": "pdf"}, CTX)
    assert excinfo.value.reason == "UNSUPPORTED_FORMAT"


def _with_doctype(data: bytes, decl: bytes) -> bytes:
    # XML 宣言があればその直後に、無ければ先頭に DOCTYPE を差し込む。
    if data.lstrip().startswith(b"<?xml"):
        head, sep, rest = data.partition(b"?>")
        return head + sep + decl + rest
    return decl + data


@pytest.mark.parametrize(
    "decl",
    [
        b'<!DOCTYPE worksheet [<!ENTITY a "aaaaaaaaaa">]>',
        b'<!DOCTYPE worksheet SYSTEM "file:///etc/hostname">',
        b"<!DOCTYPE worksheet>",
    ],
)
def test_load_xlsx_doctype_in_worksheet_is_rejected_before_parse(mocker, decl):
    # 正当な xlsx の部品は DOCTYPE を持たない。エンティティ宣言や外部参照の入口ごと、
    # 形の検査の時点で FILE_PARSE_ERROR として止める（pandas まで行かない）。
    ref = _rewrite_xlsx(_sparse_xlsx_ref(3, 1), lambda d: _with_doctype(d, decl))
    spy = mocker.spy(pd, "read_excel")
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": ref}, {}, CTX)
    assert ei.value.reason == "FILE_PARSE_ERROR"
    assert "DOCTYPE" in ei.value.message
    assert spy.call_count == 0


def test_load_xlsx_doctype_in_other_xml_part_is_rejected():
    extra = {"xl/custom.xml": b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "v">]><x>&e;</x>'}
    ref = _rewrite_xlsx(_sparse_xlsx_ref(3, 1), lambda d: d, extra=extra)
    with pytest.raises(NodeError) as ei:
        FileLoadNode().run({"file": ref}, {}, CTX)
    assert ei.value.reason == "FILE_PARSE_ERROR"
