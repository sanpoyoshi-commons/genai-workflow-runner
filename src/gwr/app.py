"""app — フロー 1 本を入力契約から出力写像まで通す実行アプリ。

invoke()：源内OSS のリクエストの inputs を受け、bind_inputs → Runner.run → bind_outputs を行い
源内OSS のレスポンス {outputs, artifacts} を返す。未捕捉エラーは利用者向けメッセージ（座標＋理由）と
error フィールドへ写像する（値は出さない）。

外部 I/O は持たない。LLM/検索/CI はアダプタ注入（本番＝源内OSS／テスト＝Fake）。
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from gwr.config import ConfigManager
from gwr.contract import (
    ContractError,
    bind_inputs,
    bind_outputs,
    parse_inputs,
    parse_outputs,
    to_genai_ui_spec,
)
from gwr.envelope import Envelope
from gwr.nodes.base import NodeContext
from gwr.registry import build_default_registry
from gwr.runner import Runner, RunnerError, ValidationReport
from gwr.validate import validate_flow

# 理由コード → 利用者向けメッセージ。値はエコーせず座標で特定させる。
_USER_MESSAGES = {
    "REQUIRED_MISSING": "必須の入力が不足しています。",
    "REQUIRED_EMPTY": "必須の入力が空です。",
    "NOT_NUMERIC": "数値であるべき項目が数値ではありません。",
    "BELOW_MIN": "入力値が下限を下回っています。",
    "ABOVE_MAX": "入力値が上限を超えています。",
    "TOO_SHORT": "入力が短すぎます。",
    "TOO_LONG": "入力が長すぎます。",
    "INVALID_TYPE": "入力の形式が正しくありません。",
    "NOT_IN_ITEMS": "選択肢にない値が入力されています。",
    "ROW_LIMIT_EXCEEDED": "ファイルの行数が上限を超えています。",
    "FILE_PARSE_ERROR": "ファイルを読み込めませんでした。",
    "FILE_DECODE_ERROR": "ファイルを読み込めませんでした。",
    "FILE_WRITE_ERROR": "ファイルを書き出せませんでした。",
    # 委譲先（LLM / RAG / Code Interpreter）の失敗。利用者が取る行動で 4 つに分けている
    # （再実行で直るのか、管理者へ連絡すべきか）。設定値そのものは文言に出さない。
    "DELEGATE_ENDPOINT_INVALID": (
        "外部サービスの接続先設定に問題があります。管理者に連絡してください。"
    ),
    "DELEGATE_AUTH_FAILED": "外部サービスの認証に失敗しました。管理者に連絡してください。",
    "DELEGATE_TIMEOUT": (
        "外部サービスが混み合っているか、応答が時間内に返りませんでした。"
        "時間をおいて再実行してください。"
    ),
    "DELEGATE_FAILED": (
        "外部サービスの呼び出しに失敗しました。時間をおいて再実行し、"
        "続く場合は管理者に連絡してください。"
    ),
    # 呼び出し側が締切を渡したときだけ出る（既定の invoke は締切なし）。
    "RUN_DEADLINE_EXCEEDED": (
        "処理が制限時間内に終わりませんでした。入力を小さくして再実行してください。"
    ),
}


def render_user_message(reason: str, coordinates: dict[str, Any] | None) -> str:
    """理由コード＋座標から利用者向けメッセージを組み立てる（1 始まり列表記）。"""
    base = _USER_MESSAGES.get(reason, "処理を完了できませんでした。")
    if coordinates and coordinates.get("col") is not None:
        col1 = coordinates["col"] + 1  # 0 始まり内部 → 1 始まり表示
        return f"{col1}列目: {base}"
    return base


class WorkflowApp:
    def __init__(
        self,
        flow: dict[str, Any],
        registry: dict[str, Any],
        adapters: dict[str, Any] | None = None,
        config_factory: Callable[[str], ConfigManager] | None = None,
        emit: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.flow = flow
        self.inputs = parse_inputs(flow)
        self.outputs = parse_outputs(flow)
        self.steps = flow.get("steps", [])
        self.runner = Runner(registry)
        self.adapters = adapters or {}
        self.config_factory = config_factory
        self.emit = emit

    @classmethod
    def from_toml(
        cls,
        text: str,
        adapters: dict[str, Any] | None = None,
        config_defaults: str = "",
        config_app: str = "",
        registry: dict[str, Any] | None = None,
    ) -> WorkflowApp:
        flow = tomllib.loads(text)
        registry = registry or build_default_registry()
        config_factory: Callable[[str], ConfigManager] | None = None
        if config_defaults or config_app:
            config_factory = lambda t: ConfigManager.from_toml(t, config_defaults, config_app)  # noqa: E731
        return cls(flow, registry, adapters=adapters, config_factory=config_factory)

    @classmethod
    def from_file(cls, path: str | Path, **kwargs: Any) -> WorkflowApp:
        return cls.from_toml(Path(path).read_text("utf-8"), **kwargs)

    def ui_spec(self) -> dict[str, Any]:
        """源内OSS のリクエスト形式 JSON を生成する。"""
        return to_genai_ui_spec(self.inputs)

    def validate(self) -> ValidationReport:
        return validate_flow(self.flow, self.runner.registry)

    def invoke(
        self, request_inputs: dict[str, Any], *, deadline: float | None = None
    ) -> dict[str, Any]:
        """源内OSS のリクエスト inputs → 源内OSS のレスポンス {outputs, artifacts}。

        `deadline` は `time.monotonic()` の値。過ぎると RUN_DEADLINE_EXCEEDED の
        エラー応答を返す。既定（None）は締切なし。
        """
        env = Envelope()
        ctx = NodeContext(
            config=self.config_factory,
            adapters=self.adapters,
            emit=self.emit,
            deadline=deadline,
        )
        try:
            try:
                bind_inputs(self.inputs, request_inputs, env)
                self.runner.run(self.steps, env, ctx)
                return bind_outputs(self.outputs, env)
            except (ContractError, RunnerError):
                raise
            except Exception as e:  # noqa: BLE001 — 最後の受け皿。HTTP 500 にしない
                # 例外のメッセージには入力値が入りうるため、型名だけを detail に残す
                # （detail は応答に載らない）。
                raise RunnerError("INTERNAL_ERROR", detail=type(e).__name__) from e
        except (ContractError, RunnerError) as e:
            return self._error_response(e)

    def deadline_exceeded_response(self) -> dict[str, Any]:
        """締切切れの応答（RUN_DEADLINE_EXCEEDED）。

        実行を待ちきれずに打ち切った呼び出し側（HTTP 層など）が、invoke と同じ形で返す用。
        """
        return self._error_response(RunnerError("RUN_DEADLINE_EXCEEDED"))

    def _error_response(self, error: ContractError | RunnerError) -> dict[str, Any]:
        reason = getattr(error, "reason", "ERROR")
        coordinates = getattr(error, "coordinates", None)
        message = render_user_message(reason, coordinates)
        # 中間 Envelope は破棄済み（fail-fast）。利用者にはメッセージのみ返す。
        return {
            "outputs": message,
            "artifacts": [],
            "error": {"reason": reason, "coordinates": coordinates},
        }
