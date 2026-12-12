"""invoke_jobs — Idempotency-Key 付きの /invoke を、締切を超えて走らせ続けるための記録。

呼び出し側（源内OSS の Web の worker）は、同期の応答が得られないと同じ入力で送り直す。
Idempotency-Key で送り直しを見分け、同じキーには同じ実行を返す（実行を重ねない）。
長い実行は 202＋status_url で返し、呼び出し側は status_url を polling する。

記録はプロセスのメモリにだけ置く。gwr を再起動すると消え、status_url は 404 になる。
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

# 受け付ける Idempotency-Key の形。ログや辞書のキーに使うので、短い ASCII に限る。
_KEY_PATTERN = re.compile(r"[A-Za-z0-9._:\-]{1,128}")


def valid_idempotency_key(key: str) -> bool:
    return _KEY_PATTERN.fullmatch(key) is not None


def inputs_digest(inputs: dict[str, Any]) -> str:
    """inputs の要約（同じキーで違う入力が来たことを見分ける用）。"""
    canonical = json.dumps(inputs, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class InvokeJob:
    """1 つの Idempotency-Key に対応する実行。"""

    key: str
    digest: str
    # status_url に載せる推測できない値。知っている者だけが結果を読める。
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    done: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None
    finished_at: float | None = None


class InvokeJobs:
    """実行の記録。走っている実行は消さない。終わった実行は TTL と件数の上限で消す。"""

    def __init__(
        self,
        result_ttl: float,
        max_finished: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not result_ttl > 0:
            raise ValueError("result_ttl は正の数にしてください")
        if max_finished <= 0:
            raise ValueError("max_finished は正の整数にしてください")
        self._result_ttl = result_ttl
        self._max_finished = max_finished
        self._clock = clock
        self._lock = threading.Lock()
        self._by_key: dict[str, InvokeJob] = {}
        self._by_token: dict[str, InvokeJob] = {}

    def claim(
        self, key: str, digest: str, start: Callable[[], Any | None]
    ) -> tuple[str, InvokeJob | None, Any | None]:
        """キーの実行を探し、無ければ作る。

        戻りは (状態, 実行, start の戻り)。状態は次のどれか。
        - "existing"：同じキー・同じ入力の実行がある（送り直し）。
        - "conflict"：同じキーで入力が違う。
        - "busy"：新しい実行だが start が None を返した（同時実行の上限）。
        - "new"：新しい実行を作った。start の戻り（実行の枠）を添える。
        """
        with self._lock:
            self._purge_locked()
            job = self._by_key.get(key)
            if job is not None:
                return ("existing" if job.digest == digest else "conflict", job, None)
            slot = start()
            if slot is None:
                return ("busy", None, None)
            job = InvokeJob(key=key, digest=digest)
            self._by_key[key] = job
            self._by_token[job.token] = job
            return ("new", job, slot)

    def by_token(self, token: str) -> InvokeJob | None:
        with self._lock:
            self._purge_locked()
            return self._by_token.get(token)

    def finish(self, job: InvokeJob, result: dict[str, Any] | None) -> None:
        with self._lock:
            job.result = result
            job.finished_at = self._clock()
            self._purge_locked()
        job.done.set()

    def _purge_locked(self) -> None:
        now = self._clock()
        finished = [
            (j.finished_at, j) for j in self._by_key.values() if j.finished_at is not None
        ]
        expired = [j for at, j in finished if now - at >= self._result_ttl]
        live = sorted(
            ((at, j) for at, j in finished if now - at < self._result_ttl), key=lambda p: p[0]
        )
        overflow = [j for _, j in live[: max(0, len(live) - self._max_finished)]]
        for job in [*expired, *overflow]:
            self._by_key.pop(job.key, None)
            self._by_token.pop(job.token, None)
