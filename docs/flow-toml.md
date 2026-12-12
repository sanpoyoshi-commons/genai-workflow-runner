# フロー TOML の書き方

gwr のフローは 1 つの TOML ファイルで宣言します。ファイルは 4 つのトップレベル要素で
構成されます。

```toml
version = "1"        # 1. フォーマット版（"1" を記載。将来拡張用の予約フィールドで現在は検証されない）
[[inputs]]  ...      # 2. 入力契約（利用者から受け取るもの）
[[steps]]   ...      # 3. フロー本体（やること）
[[outputs]] ...      # 4. 出力写像（利用者へ返すもの）
```

実行は **完全ステートレス・fail-fast**。1 リクエスト = 1 回の `invoke`、中間データは
プロセスメモリ内のみで、失敗時は破棄して停止します（再開・永続化はしません）。

- 入力 → [`[[inputs]]`](#1-inputs--入力契約)
- やること → [`[[steps]]`](#2-steps--フロー本体)
- 分岐・反復 → [制御フロー](#制御フローbranch--foreach)
- 出力 → [`[[outputs]]`](#3-outputs--出力写像)
- スロットとデータ受け渡し → [Envelope とスロット](#envelope-とスロット)

各ノードの細かいパラメータは [ノードリファレンス](nodes.md)、`$.` 参照や `when` 条件の
文法は [式](expressions.md) を参照してください。

---

## Envelope とスロット

ステップ間のデータ受け渡しは **Envelope** という名前空間付きの入れ物で行います。
ステップは入力をスロットから読み、出力をスロットへ書きます。スロットは
ドット区切りのパスで、慣習的に次の名前空間を使います。

| 名前空間 | 用途 | 主な書き込み元 |
|---|---|---|
| `files.<key>` | ファイル（`FileRef`） | `[[inputs]]` の file 型、`file.write`、`code_interpreter` |
| `vars.<key>` | スカラ・文字列・リスト・Doc[] | `[[inputs]]` の scalar 型、`llm`、`retrieval`、`foreach` |
| `tables.<key>` | 表（`TableRef`） | `file.load`、`file.transform` |

スロットを**読む**ときは先頭に `$.` を付けた参照式を使います（例 `$.tables.raw`）。
**書く**ときは `out` に `$.` なしのスロットパスを書きます（例 `out = "tables.raw"`）。

```toml
[[steps]]
id = "load"
type = "file.load"
in  = { file = "$.files.data" }   # files.data を読む（$. 付き）
out = "tables.raw"                # tables.raw に書く（$. なし）
```

---

## 1. `[[inputs]]` — 入力契約

`[[inputs]]` の 1 宣言から、次の **3 つが同時に導出**されます。

1. **ガバメントAI 源内 OSS の UI の自動生成** … `gwr ui-spec` が出すリクエスト形式 JSON。
2. **入力検証** … 必須・型・最小最大などを実行前に検査（fail-closed）。
3. **Runner への束縛** … file は `files.<key>`、scalar は `vars.<key>` へ自動で入る。

```toml
[[inputs]]
key = "data"          # 束縛先スロット名（→ files.data または vars.data）
type = "file"         # コンポーネント種別（下表）
label = "対象Excel"   # UI の表示名（省略時は key）
required = true       # 必須か（省略時 false）。空文字・空白のみは弾かれる
accept = "..."        # type 固有の任意パラメータ（下表）
```

### コンポーネント種別と束縛先

| `type` | 束縛先 | 値 | 任意パラメータ |
|---|---|---|---|
| `text` | `vars.<key>` | 文字列 | `desc` `min_length` `max_length` `default_value` |
| `textarea` | `vars.<key>` | 文字列 | `desc` `min_length` `max_length` `default_value` |
| `number` | `vars.<key>` | int/float | `desc` `min` `max` `default_value` |
| `file` | `files.<key>` | `FileRef`（`multiple=true` なら `FileRef[]`） | `desc` `accept` `multiple` `max_size` `max_file_count` |
| `select` | `vars.<key>` | 選択値 | `desc` `items`（**必須**） `default_value` |
| `checkbox` | `vars.<key>` | 選択値の配列 | `desc` `items`（**必須**） `default_value` |
| `radio` | `vars.<key>` | 選択値 | `desc` `items`（**必須**） `default_value` |
| `hidden` | `vars.<key>` | 文字列 | `default_value` |

- `select` / `checkbox` / `radio` は `items` が無いと検証エラー（`INPUT_MISSING_ITEMS`）。
- `number` は文字列で来ても数値化し、整数なら int に丸めます。非数値は `NOT_NUMERIC`。
  `NaN`・`inf` などの有限でない値と、真偽値（`true` / `false`）も `NOT_NUMERIC` です。
- `checkbox` の値は内部でカンマ区切り → 配列に正規化されます。文字列の配列のまま送っても構いません。
- 送られた値の型は宣言した `type` と照合します。`text` / `textarea` / `select` / `radio` /
  `hidden` は文字列だけ、`checkbox` は文字列の配列（またはカンマ区切りの文字列）だけを受け付け、
  それ以外は `INVALID_TYPE` です。
- `select` / `radio` / `checkbox` の値は `items` と照合し、ないものは `NOT_IN_ITEMS` です。
  `items` は値の並び（`["a", "b"]`）か `value` を持つ表の並び（`[{ label = "甲", value = "a" }]`）で、
  数値で書いた場合は文字列の形（`1` → `"1"`）で照合します。任意項目の空欄（空文字・空の配列）は未選択として通ります。
- 予約キー `conversation_history`（会話継続用）は宣言すると自動的に `hidden` 固定。
- **`required = true` は「キーの存在」ではなく「値が入っていること」を見ます。**
  キー自体が無い（値が `null` の場合を含む）なら `REQUIRED_MISSING`、キーはあるが**空**なら `REQUIRED_EMPTY`。
  任意項目の `null` も「送られていない」と同じに扱い、`default_value` があればそれが入ります。
  空の判定は前後の空白を除いたうえで行い、**半角/全角スペース・タブ・改行のみも空**とみなします
  （HTML5 の `required` と意味を揃えるため）。値そのものは trim せずに束縛します。
  `default_value` があれば未指定時にそれが入る。

> ファイルの受信形式（源内OSS 本来の `inputs.files[]` 集約形と per-key 形の両対応）は
> 仕様としては自動処理されるので、フロー作者が意識する必要はありません。

---

## 2. `[[steps]]` — フロー本体

`[[steps]]` は**宣言順に並んだフラットなリスト**です。各ステップは共通の骨格を持ちます。

```toml
[[steps]]
id   = "agg"                       # ステップ ID（フロー内で一意・必須）
type = "file.transform"            # ノード種別（必須）
in   = { table = "$.tables.raw" }  # 入力（ノード入力名 → 参照/リテラル）
out  = "tables.summary"            # 出力スロット（文字列 or テーブル）
# --- 以下はノード固有のパラメータ（例：file.transform の ops）---
ops  = [{ op = "groupby", by = ["部署"], agg = { "売上" = "sum" } }]
# --- 以下は任意の共通制御キー ---
next     = "write"                 # 次に飛ぶ ID（省略時は次のステップへ）
on_error = "fail"                  # エラー時の挙動（既定 fail）
```

### `in` — 入力

`in` はノードの入力名をキー、参照式またはリテラルを値にしたテーブルです。

- `$.` で始まる文字列は**参照**として解決されます（例 `"$.tables.raw"`、`"$.vars.docs[0].content"`）。
  参照式は `$.` を含めて **2048 文字以内**です（超えると `BAD_REFERENCE`）。
- それ以外はそのまま**リテラル**として渡ります（例 `in = { question = "データが空です" }`）。

各ノードが受け取る入力名は [ノードリファレンス](nodes.md) を参照。

### `out` — 出力

ノードの結果を Envelope のスロットへ書きます。2 形式あります。

```toml
# 単一出力：ノードの主要出力を 1 スロットへ
out = "tables.summary"

# 複数出力：ノード出力名 → スロットのマップ（code_interpreter など）
out = { artifacts = "files.charts", output = "vars.msg" }
```

### `next` と終端

- `next` 省略時は、リスト上の**次のステップへフォールスルー**します。
- `next = "<id>"` で任意のステップへジャンプできます。
- `next = "__end__"` でフローを正常終了します（予約 ID）。
  最後のステップでないところで「ここで終わり」にしたいとき必須
  （例：`write` の後に `empty` へ落ちないよう `next = "__end__"`）。
- `next` や `branch` で前へ戻ると繰り返しになります。無限ループの保険として、
  トップレベルのステップ実行の回数は「ステップ数 × 1000 + 1000」と **10,000** の小さい方が
  上限で、超えると `STEP_LIMIT_EXCEEDED` で停止します（`foreach` の `body` の実行は数えません）。

### `on_error` — ステップのエラー方針

| `on_error` | 挙動 |
|---|---|
| `fail`（既定） | そのステップで停止しフロー全体を失敗させる（fail-fast）。 |
| `skip` | そのステップを飛ばして続行（出力は書かない）。 |
| `default` | ステップの `default` 値を出力スロットへ書いて続行。 |

```toml
[[steps]]
id = "agg"
type = "file.transform"
in = { table = "$.tables.raw" }
out = "tables.summary"
on_error = "default"
default = { columns = [], data = [] }   # 失敗時に書く値
ops = [ ... ]
```

ノードの中で起きた**想定外の失敗**（ライブラリが投げた例外など）も、この方針の対象です。
`fail` では `error.reason` に `NODE_FAILED` が返ります（例外のメッセージは入力値を含みうるため
応答にもログにも載せません）。

委譲ノード（`llm` / `retrieval` / `code_interpreter` / `judge`）の失敗も、この方針の対象です。

- **既定（`fail`）では止まります。** 委譲先に繋がらない・認証に失敗した・時間内に返って
  こないといった失敗は、そのステップでフロー全体を失敗させ、`error.reason` に
  `DELEGATE_*`（下記）を返します。
- **`skip` / `default` を明示したときだけ続行します。**
- **続行させると、結果が欠落したまま成功応答が返ります。** 例えば要約の `llm` ステップに
  `on_error = "default"` を付けると、委譲先が落ちていても `default` の値（空文字など）が
  そのまま `outputs` に載り、利用者からは「要約が空の成功」に見えます。委譲ノードに
  `skip` / `default` を付けるのは、**欠落しても意味が通る**出力に限ってください。

---

## 制御フロー（`branch` / `foreach`）

`branch` と `foreach` は Runner が直接解釈する制御ステップで、レジストリ上の
「ノード」ではありません（`registry` に登録された他ステップとは別扱い）。

### `branch` — 条件分岐

`when`（CEL 条件式）を評価し、真なら `then`、偽なら `else` の ID へジャンプします。

```toml
[[steps]]
id = "gate"
type = "branch"
when = "len($.tables.summary.data) == 0"   # CEL 条件（bool を返すこと）
then = "empty"                             # 真のとき飛ぶ ID
else = "write"                             # 偽のとき飛ぶ ID
```

- `then` / `else` には `__end__` も指定でき、その場で正常終了します。
- `when` の文法・使える関数は [式 → 条件評価](expressions.md#条件評価cel) を参照。
- `when` がコンパイルできない・bool を返さない場合は検証/実行時にエラー。

### `foreach` — 反復

リスト参照を走査し、各要素について `body`（ステップ ID 列）を実行、`collect` の値を
`out` へ集約します。

```toml
[[steps]]
id = "loop"
type = "foreach"
foreach = "$.vars.items"   # 反復対象のリスト参照
as = "item"                # 各要素を束縛する変数名（→ vars.item、既定 "item"）
body = ["score"]           # 各要素について実行するステップ ID 列
collect = "$.vars.one"     # 各反復後に集約する値の参照
out = "vars.scores"        # collect の結果リストを書くスロット

# body に挙げたステップは直線走査から除外され、foreach 経由でのみ実行される
[[steps]]
id = "score"
type = "llm"
config_type = "scoring"
in = { item = "$.vars.item" }
out = "vars.one"
```

- 反復ごとに `vars.<as>`（既定 `vars.item`）へ当該要素が入ります。
- `body` に挙げた ID は**直線走査の対象外**になり、foreach の中だけで実行されます。
- 反復数の上限は既定 **1000**（`GWR_MAX_FOREACH_ITEMS` で可変）。超過は
  `FOREACH_LIMIT_EXCEEDED` で停止（入力由来リストによる暴走防止）。
- 参照先が `null` のときは空リスト扱い、リストでなければ `FOREACH_NOT_LIST`。

---

## 3. `[[outputs]]` — 出力写像

Envelope のスロットを、源内OSS のレスポンスの `outputs`（テキスト）／`artifacts`（ファイル）へ
写像します。**利用者自身のデータ**なので値を含めて返します。

```toml
[[outputs]]
key = "msg"            # 出力の論理名
from = "$.vars.msg"    # 取り出すスロット参照（必須）
type = "text"          # "text"（既定）または "file"
label = "要約メッセージ" # 見出し（text のとき "## ラベル" として付く）
```

- `type = "text"`：値を文字列化し、`label` があれば `## ラベル` 見出し付きで連結。
  複数の text 出力は空行 2 つで結合され、1 つの Markdown 文字列 `outputs` になります。
- `type = "file"`：参照先が `FileRef`（`contents` を持つ）なら `artifacts` に積みます。
  ファイル名は `FileRef` の名前 → `label` → `key` の順で決まります。

### エラー時のレスポンス

入力検証や実行が失敗すると、`invoke` は値を出さず次を返します（中間データは破棄済み）。

```json
{
  "outputs": "3列目: ファイルを読み込めませんでした。",
  "artifacts": [],
  "error": { "reason": "FILE_PARSE_ERROR", "coordinates": { "col": 2 } }
}
```

利用者向けメッセージは**理由コード＋座標（行・列番号）のみ**で、セル値は載せません
（値フリーの方針）。

#### 実行時の理由コード一覧

`error.reason` に入る値のうち、**利用者向けの個別メッセージを持つもの**です。
これ以外の理由コードは「処理を完了できませんでした。」という汎用メッセージになります
（フロー作成者向けの誤りで、利用者に個別の説明をしても直せないため）。

> この表は実装の `_USER_MESSAGES` と**テストで突合**しています（`tests/test_user_messages.py`）。
> 片方だけ増減するとテストが落ちます。

| `reason` | 出る場面 | 利用者向けメッセージ | 典型的な直し方 |
|---|---|---|---|
| `REQUIRED_MISSING` | `required = true` の入力のキー自体が来ていない（値が `null` の場合を含む）。 | 必須の入力が不足しています。 | その項目を送る。フォーム経由なら入力欄が出ているか、`--set <key>=<値>` を付け忘れていないか確認する。 |
| `REQUIRED_EMPTY` | `required = true` の入力が空（空文字・空白のみ）。 | 必須の入力が空です。 | その項目に値を入れる。半角/全角スペース・タブ・改行だけでは通らない。 |
| `NOT_NUMERIC` | `type = "number"` に数値化できない値が来た。 | 数値であるべき項目が数値ではありません。 | 数字だけを入れる（桁区切りや単位を外す）。 |
| `BELOW_MIN` | `number` の値が `min` を下回った。 | 入力値が下限を下回っています。 | `min` 以上の値にする。 |
| `ABOVE_MAX` | `number` の値が `max` を超えた。 | 入力値が上限を超えています。 | `max` 以下の値にする。 |
| `TOO_SHORT` | `text` / `textarea` が `min_length` 未満。 | 入力が短すぎます。 | `min_length` 以上の長さにする。 |
| `TOO_LONG` | `text` / `textarea` が `max_length` 超過。 | 入力が長すぎます。 | `max_length` 以下に縮める。 |
| `INVALID_TYPE` | `text` / `textarea` / `select` / `radio` / `hidden` に文字列以外（配列・オブジェクト・数値・真偽値）が来た。`checkbox` に文字列の配列でもカンマ区切りの文字列でもない値が来た。 | 入力の形式が正しくありません。 | 文字列で送る（`checkbox` は文字列の配列かカンマ区切りの文字列）。フォーム経由で出るなら送信側の不具合。 |
| `NOT_IN_ITEMS` | `select` / `radio` / `checkbox` に `items` にない値が来た。 | 選択肢にない値が入力されています。 | `items` の値（表で書いたなら `value`）から選ぶ。大文字・小文字も区別する。 |
| `ROW_LIMIT_EXCEEDED` | `file.load` の行数が上限（既定 100,000）を超えた。 | ファイルの行数が上限を超えています。 | 行数を減らすか、step の `max_rows` を上げる。 |
| `FILE_PARSE_ERROR` | csv/xlsx として読めなかった。 | ファイルを読み込めませんでした。 | 対応形式（csv / xlsx）で保存し直す。破損していないか確認する。 |
| `FILE_DECODE_ERROR` | base64 として復号できなかった。 | ファイルを読み込めませんでした。 | 送信側のエンコードを確認する（通常は送信経路の不具合）。 |
| `FILE_WRITE_ERROR` | `file.write` が xlsx を書き出せなかった（例：セルに表計算ソフトで扱えない制御文字がある）。 | ファイルを書き出せませんでした。 | 元データから制御文字（改行・タブ以外の不可視文字）を取り除く。取り除けないなら `format = "csv"` で出す。 |
| `DELEGATE_ENDPOINT_INVALID` | 委譲先（LLM / RAG / Code Interpreter）の接続先が公開 HTTPS として不正。または、非同期応答の `status_url` が接続先と別オリジン（scheme・ホスト・ポートのどれかが違う）。 | 外部サービスの接続先設定に問題があります。管理者に連絡してください。 | 運用者が `GWR_*_ENDPOINT` を見直す（https か、ホスト名があるか、内部宛でないか、委譲先が `status_url` に使うオリジンと揃っているか）。別オリジンの `status_url` へは資格情報を送らずに打ち切ります。 |
| `DELEGATE_AUTH_FAILED` | 委譲先の認証に失敗した（トークン取得の失敗、または 401 / 403）。 | 外部サービスの認証に失敗しました。管理者に連絡してください。 | 運用者が `GWR_*_API_KEY` や Keycloak の資格情報を見直す。 |
| `DELEGATE_TIMEOUT` | 委譲先が時間内に応答しなかった（タイムアウト、ポーリング打ち切り、429）。 | 外部サービスが混み合っているか、応答が時間内に返りませんでした。時間をおいて再実行してください。 | 時間をおいて再実行する。続くなら運用者がタイムアウト値と委譲先の負荷を見直す。 |
| `DELEGATE_FAILED` | 上記以外の委譲失敗（接続失敗、委譲先が返したエラー、想定外の応答）。 | 外部サービスの呼び出しに失敗しました。時間をおいて再実行し、続く場合は管理者に連絡してください。 | 時間をおいて再実行する。続くなら運用者がサーバのログ（トレースバックに url・status・応答本文が出る）を見る。 |
| `RUN_DEADLINE_EXCEEDED` | 呼び出し側が渡した実行の締切を過ぎた（MCP の `gwr_dry_run` は 60 秒。`gwr run` / `gwr serve` は締切なし）。 | 処理が制限時間内に終わりませんでした。入力を小さくして再実行してください。 | 入力（foreach の対象リストなど）を小さくする。フロー作成者は反復と委譲の回数を見直す。 |

座標（`coordinates`）が付くのは `DataError` 由来のものだけで、入力契約の違反では `null` です。

上表以外の理由コード（`UNKNOWN_NODE_TYPE` / `BRANCH_EVAL_FAILED` / `FOREACH_NOT_LIST` /
`FOREACH_LIMIT_EXCEEDED` / `STEP_LIMIT_EXCEEDED` / 各ノードのエラーなど）は、
**フロー定義側の誤り**なので利用者には汎用メッセージを返します。`error.reason` には
**理由コードだけ**が入り（詳細は応答に載せません）、フロー作成者は `gwr run` の例外
メッセージで詳細を確認します。

想定外の失敗も汎用メッセージになります。ノードの中で起きたものは `NODE_FAILED`、
ノードの外（入力の束縛・出力の写像など）で起きたものは `INTERNAL_ERROR` です。
どちらも HTTP 500 にはせず、ほかのエラーと同じ `{outputs, artifacts, error}` の形で返します。
例外のメッセージは入力値を含みうるため、詳細には**例外の型名だけ**を残します。

##### どこに何を出すかの線引き

| 面 | 見る人 | 出るもの |
|---|---|---|
| `error.reason` と利用者向けメッセージ | 利用者 | 理由コードと定型文だけ。**設定値（url・ホスト名・応答本文）は出しません** |
| 起動時のエラーメッセージ・トレースバック・サーバのログ | 運用者・フロー作成者 | url・ホスト名・status・応答本文。**出さないと直せない**ので出します |

委譲先の接続先が不正な場合、`llm` は**起動時**に（接続先はアダプタ生成時に検証されるため）、
`retrieval` / `code_interpreter` / `judge` は**実行時**に落ちます。前者は `gwr serve` / `gwr run` が
1 行のメッセージを出して終了し、後者は `DELEGATE_ENDPOINT_INVALID` として利用者へ返ります。

---

## 完成例

`file.load → 集計 → 要約 → 空判定 → 出力` の一通りは
[`examples/poc.toml`](../examples/poc.toml) を参照してください。書いたら必ず
[`gwr validate`](cli.md#validate) で構文・データフロー・型を静的チェックしてから動かします。
