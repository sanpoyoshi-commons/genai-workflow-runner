"""serve — /invoke を出す HTTP 層（源内OSS の Web プロトコル準拠の AI アプリ化）。

源内OSS の Web が `{inputs}` を POST し、本サービスが `{outputs, artifacts}` を返す。
起動時に全フローを検証し、不正なら fail-closed で起動を拒否する。

/invoke は既定で 25 秒の締切を持つ。呼び出し側（源内OSS の Web の worker）は既定 30 秒で
待つのをやめ、同期の応答が得られなかった要求を同じ入力で送り直す。締切を呼び出し側の
待ち時間より短くして、必ず応答を返し、送り直しで実行が積み上がらないようにする。

`Idempotency-Key` ヘッダ付きの /invoke は、締切を過ぎても実行を止めず、202＋status_url を
返す。同じキーの送り直しには同じ実行を返す（gwr.invoke_jobs）。呼び出し側は status_url を
GET で polling し、`{status: "COMPLETED", outputs, artifacts}` を受け取る。

FastAPI は任意依存（`pip install gwr[serve]`）。本モジュールは import 時に FastAPI を要求する。

注意：FastAPI のパラメータ内省は実体の型注釈を要求するため、本モジュールでは
`from __future__ import annotations`（注釈の文字列化）を使わない。
"""

import hmac
import json
import threading
import time
from typing import Any

from gwr.app import WorkflowApp
from gwr.invoke_jobs import InvokeJobs, inputs_digest, valid_idempotency_key

# /invoke の本文の上限（バイト）。ファイルは base64 で本文に入るため、元の大きさの約 4/3 になる。
DEFAULT_MAX_BODY_BYTES = 32 * 1024 * 1024

_STATUS_PREFIX = "/invoke/status/"

# API キーと本文の大きさの検査を通さない経路。完全に一致する要求だけを通し、ほかはすべて検査する。
# 検査する側を並べると、ルータが同じ経路とみなす別の書き方（末尾の改行など）が検査を抜ける。
_OPEN_PATHS = frozenset(
    {
        "/healthz",
        "/ui-spec",
        # FastAPI が出す文書
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
        "/openapi.json",
    }
)

# /invoke の締切（秒）。呼び出し側の待ち時間の既定（30 秒）より、応答を書き出す余裕の分だけ短い。
DEFAULT_INVOKE_TIMEOUT_SECONDS = 25.0

# 同時に走らせる /invoke の上限。締切で打ち切った後も裏で走り続けている実行を含めて数える。
DEFAULT_MAX_CONCURRENT_INVOKES = 8

# Idempotency-Key 付きの実行の締切（秒）。呼び出し側は status_url を polling して待つので長い。
DEFAULT_ASYNC_INVOKE_TIMEOUT_SECONDS = 3600.0

# 終わった実行の結果を status_url で読めるようにしておく時間（秒）と、件数の上限。
DEFAULT_ASYNC_RESULT_TTL_SECONDS = 3600.0
DEFAULT_ASYNC_MAX_FINISHED = 256

# 締切までの間に、実行が終わったかを確かめる間隔（秒）。
_POLL_SECONDS = 0.02


def create_app(
    workflow: WorkflowApp,
    validate_on_startup: bool = True,
    api_key: str | None = None,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    invoke_timeout: float = DEFAULT_INVOKE_TIMEOUT_SECONDS,
    max_concurrent_invokes: int = DEFAULT_MAX_CONCURRENT_INVOKES,
    async_invoke_timeout: float = DEFAULT_ASYNC_INVOKE_TIMEOUT_SECONDS,
    async_result_ttl: float = DEFAULT_ASYNC_RESULT_TTL_SECONDS,
    async_max_finished: int = DEFAULT_ASYNC_MAX_FINISHED,
) -> Any:
    """WorkflowApp を /invoke エンドポイントとして公開する FastAPI アプリを返す。

    api_key を渡すと、源内OSS の Web の ExApp 呼び出しと同じ `x-api-key` ヘッダを検証する
    （一致しなければ 401）。None なら認証なし（ローカル確認用）。空文字は空ヘッダと一致して
    しまうため、設定ミスとして ValueError で拒否する。検証しないのは /healthz・/ui-spec と
    FastAPI の文書の経路だけで、無い経路への要求もキーが無ければ 404 ではなく 401 になる。

    キーの検証と本文の大きさの検査は、本文を読む前に ASGI の層で行う。キーの無い要求に
    本文の受信・JSON 解析をさせないため。上限を超えた本文は 413 で打ち切る。

    /invoke はフローを別スレッドで走らせ、`invoke_timeout` 秒で待つのをやめて
    RUN_DEADLINE_EXCEEDED の応答を返す。同じ時刻を Runner の締切にも渡すので、裏の実行は
    次のノードの前で止まる（呼び出し中のノードは中断しない）。走っている実行が
    `max_concurrent_invokes` に達していれば 503 を返す。/healthz はスレッドを使わずに応答する。

    `Idempotency-Key` 付きの /invoke は、実行を `async_invoke_timeout` 秒まで走らせ続ける。
    `invoke_timeout` までに終われば 200 で結果を、終わらなければ 202＋status_url を返す。
    同じキーの送り直しには同じ実行を返し（終わっていれば 200 で結果）、同じキーで入力が
    違えば 409。終わった結果は `async_result_ttl` 秒・最大 `async_max_finished` 件まで残す。
    """
    import anyio
    from fastapi import FastAPI, Header  # 遅延 import（任意依存）
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel, Field

    if api_key == "":
        raise ValueError("api_key が空文字です（空の x-api-key と一致するため拒否）")
    if max_body_bytes <= 0:
        raise ValueError("max_body_bytes は正の整数にしてください")
    if not invoke_timeout > 0:
        raise ValueError("invoke_timeout は正の数にしてください")
    if max_concurrent_invokes <= 0:
        raise ValueError("max_concurrent_invokes は正の整数にしてください")
    if not async_invoke_timeout > 0:
        raise ValueError("async_invoke_timeout は正の数にしてください")
    jobs = InvokeJobs(result_ttl=async_result_ttl, max_finished=async_max_finished)

    if validate_on_startup:
        report = workflow.validate()
        if not report.ok:
            raise RuntimeError(f"フロー検証に失敗（起動拒否）: {report.issues}")

    class InvokeRequest(BaseModel):
        """源内OSS の Web からの送出形式 {inputs: {...}}。"""

        inputs: dict[str, Any] = Field(default_factory=dict)

    slots = _InvokeSlots(max_concurrent_invokes)
    limiter = anyio.CapacityLimiter(max_concurrent_invokes)

    api = FastAPI(title="gwr")
    api.add_middleware(_InvokeGuard, api_key=api_key, max_body_bytes=max_body_bytes)

    @api.get("/ui-spec")
    def ui_spec() -> dict[str, Any]:
        """源内OSS のチーム管理に登録するリクエスト形式 JSON を返す。"""
        return workflow.ui_spec()

    @api.get("/healthz")
    async def healthz() -> dict[str, str]:
        # async にしてスレッドプールを使わない。/invoke が詰まっても応答できるように。
        return {"status": "ok"}

    def busy() -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"detail": "too many concurrent invocations"},
            headers={"Retry-After": "60"},
        )

    async def invoke_with_key(key: str, inputs: dict[str, Any]) -> dict[str, Any] | JSONResponse:
        if not valid_idempotency_key(key):
            return JSONResponse(status_code=400, content={"detail": "invalid Idempotency-Key"})
        state, job, run = jobs.claim(key, inputs_digest(inputs), slots.try_acquire)
        if state == "busy":
            return busy()
        if state == "conflict":
            return JSONResponse(
                status_code=409,
                content={"detail": "Idempotency-Key was used with different inputs"},
            )
        assert job is not None
        if state == "new":
            assert run is not None
            slot: _InvokeRun = run
            claimed = job
            deadline = time.monotonic() + async_invoke_timeout

            def work() -> None:
                # 呼び出し側を待たせない実行。枠は実行が終わるまで持つ。
                result: dict[str, Any] | None = None
                try:
                    slot.start()
                    result = workflow.invoke(inputs, deadline=deadline)
                finally:
                    jobs.finish(claimed, result)
                    slot.finish()

            threading.Thread(target=work, name="gwr-invoke", daemon=True).start()
            with anyio.move_on_after(invoke_timeout):
                while not job.done.is_set():
                    await anyio.sleep(_POLL_SECONDS)
        if job.done.is_set() and job.result is not None:
            return job.result
        return JSONResponse(
            status_code=202,
            content={
                "status": "IN_PROGRESS",
                "status_url": f"{_STATUS_PREFIX}{job.token}",
                "request_id": job.request_id,
            },
        )

    @api.get(_STATUS_PREFIX + "{token}", response_model=None)
    async def invoke_status(token: str) -> dict[str, Any] | JSONResponse:
        # 認証は _InvokeGuard が済ませている。token は推測できない値で、知っている者だけが読める。
        job = jobs.by_token(token)
        if job is None:
            return JSONResponse(status_code=404, content={"detail": "unknown request"})
        if not job.done.is_set():
            return {"status": "IN_PROGRESS"}
        if job.result is None:
            return {"status": "ERROR", "error": {"reason": "INTERNAL_ERROR"}}
        # フローの失敗（error 付きの応答）も、同期の応答と同じく完了として返す。
        return {"status": "COMPLETED", **job.result}

    @api.post("/invoke", response_model=None)
    async def invoke(
        payload: InvokeRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any] | JSONResponse:
        # 認証と本文の上限は _InvokeGuard が本文を読む前に済ませている。
        if idempotency_key is not None:
            return await invoke_with_key(idempotency_key, payload.inputs)
        run = slots.try_acquire()
        if run is None:
            return busy()
        deadline = time.monotonic() + invoke_timeout

        def work() -> dict[str, Any] | None:
            if not run.start():
                return None  # 始まる前に打ち切られた（枠は打ち切った側が返した）
            try:
                return workflow.invoke(payload.inputs, deadline=deadline)
            finally:
                run.finish()

        result: dict[str, Any] | None = None
        try:
            with anyio.move_on_after(invoke_timeout):
                result = await anyio.to_thread.run_sync(
                    work, abandon_on_cancel=True, limiter=limiter
                )
        finally:
            if result is None:
                run.abandon()
        if result is None:
            return workflow.deadline_exceeded_response()
        return result

    return api


class _InvokeSlots:
    """走っている /invoke の数を数える。

    枠は、スレッドの実行が実際に終わったときに返す。締切で待つのをやめた後も、裏の実行は
    今のノードが終わるまで走り続けるため、待つのをやめた時点で返すと実行が積み上がる。
    """

    def __init__(self, capacity: int) -> None:
        self._capacity = capacity
        self._running = 0
        self._lock = threading.Lock()

    def try_acquire(self) -> "_InvokeRun | None":
        with self._lock:
            if self._running >= self._capacity:
                return None
            self._running += 1
        return _InvokeRun(self)

    def release(self) -> None:
        with self._lock:
            self._running -= 1


class _InvokeRun:
    """1 回の /invoke が持つ枠。

    枠を返すのは、実行を終えたスレッドか、始まる前に打ち切った側のどちらか一方だけ。
    """

    def __init__(self, slots: _InvokeSlots) -> None:
        self._slots = slots
        self._lock = threading.Lock()
        self._started = False
        self._abandoned = False
        self._released = False

    def start(self) -> bool:
        """スレッドが実行を始める。打ち切り済みなら False（何もしない）。"""
        with self._lock:
            if self._abandoned:
                return False
            self._started = True
            return True

    def finish(self) -> None:
        self._release_once()

    def abandon(self) -> None:
        """待つのをやめる。まだ始まっていなければ、ここで枠を返す。"""
        with self._lock:
            self._abandoned = True
            started = self._started
        if not started:
            self._release_once()

    def _release_once(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        self._slots.release()


class _InvokeGuard:
    """_OPEN_PATHS のほかのすべての要求を、本文を読む前に検査する ASGI ミドルウェア。

    1. api_key が設定されていれば x-api-key を定数時間で比較し、不一致は 401。
    2. Content-Length が上限を超えれば 413。
    3. Content-Length の無い送信（chunked）は受信した累計で数え、超えた時点で 413。
    """

    def __init__(self, app: Any, api_key: str | None, max_body_bytes: int) -> None:
        self.app = app
        self.api_key = api_key.encode("utf-8") if api_key is not None else None
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        # 経路は整えずに比べる。整え方がルータと食い違うと、検査を抜ける経路ができるため。
        if scope["type"] != "http" or scope.get("path") in _OPEN_PATHS:
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        if self.api_key is not None:
            provided = headers.get(b"x-api-key", b"")
            if not hmac.compare_digest(provided, self.api_key):
                await _reply(send, 401, "invalid api key")
                return

        length = headers.get(b"content-length")
        if length is not None:
            if not length.isdigit() or int(length) > self.max_body_bytes:
                await _reply(send, 413, "request body too large")
                return

        from fastapi import HTTPException  # 遅延 import（任意依存）

        received = 0
        limit = self.max_body_bytes

        async def limited_receive() -> Any:
            # FastAPI は本文読込中の HTTPException だけを 400 に包まず素通しする。
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(status_code=413, detail="request body too large")
            return message

        await self.app(scope, limited_receive, send)


async def _reply(send: Any, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
