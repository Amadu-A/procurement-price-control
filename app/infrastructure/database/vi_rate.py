# app/infrastructure/database/vi_rate.py
"""Единая очередь HTTP ВИ. Сеансовая блокировка не открывает транзакцию на время сети."""

import asyncio
from contextlib import contextmanager
from time import monotonic, sleep

import asyncpg

from app.application.source_ports import SourceAccessError

_LOCK = 7142800650363


class RequestWindow:
    def __init__(self, settings):
        self.database = settings.database_url
        self.rpm = settings.vi_openapi_rpm
        self.interval = settings.vi_openapi_interval_seconds
        # Поддерживается ровно один одновременный HTTP для этой организации.
        assert settings.vi_openapi_max_inflight == 1

    async def connect(self):
        db = self.database
        return await asyncpg.connect(
            host=db.host,
            port=db.port,
            user=db.username,
            password=db.password,
            database=db.database,
            timeout=5,
            command_timeout=100,
        )

    @contextmanager
    def slot(self, method, cycle, trace=None):
        entered = monotonic()
        if trace is None:
            trace = {}
        with asyncio.Runner() as loop:
            conn = loop.run(self.connect())
            try:
                # PostgreSQL обслуживает ожидающих по очереди, включая ручную котировку.
                loop.run(conn.execute("SELECT pg_advisory_lock($1::bigint)", _LOCK))
                while True:
                    delay = loop.run(
                        conn.fetchval(
                            """
                    WITH recent AS (SELECT started FROM vi_requests
                        WHERE started > statement_timestamp()-interval '60 seconds'
                        ORDER BY started DESC LIMIT $1)
                    SELECT extract(epoch FROM greatest(
                        (SELECT max(started) FROM recent)+$2::float*interval '1 second',
                        (SELECT min(started)+interval '60 seconds' FROM recent HAVING count(*) >= $1),
                        (SELECT max(retry_at) FROM vi_requests WHERE retry_at IS NOT NULL)
                    )-clock_timestamp())::float""",
                            self.rpm,
                            self.interval,
                        )
                    )
                    if not delay or delay <= 0:
                        break
                    if delay > 60:
                        raise SourceAccessError("Общая пауза OpenAPI", 429, retry_after=delay)
                    sleep(delay)
                ident = loop.run(
                    conn.fetchval(
                        """INSERT INTO vi_requests(method,cycle_id,term,position,wait_ms,direction,signature)
                        VALUES($1,$2,$3,$4,$5,$6,$7) RETURNING id""",
                        method,
                        cycle,
                        trace.get("term"),
                        trace.get("position"),
                        round((monotonic() - entered) * 1000),
                        trace.get("direction", "unknown"),
                        trace.get("signature"),
                    )
                )

                started = monotonic()
                trace["wait_ms"] = round((started - entered) * 1000)

                def note(status, seconds):
                    loop.run(
                        conn.execute(
                            """UPDATE vi_requests SET status=$2,
                        retry_at=CASE WHEN $3::float>0 THEN clock_timestamp()+$3::float*interval '1 second' END
                        WHERE id=$1""",
                            ident,
                            status,
                            float(seconds),
                        )
                    )

                try:
                    yield note
                finally:
                    trace["network_ms"] = max(
                        0, round((monotonic() - started) * 1000) - trace.get("decode_ms", 0)
                    )
                    loop.run(
                        conn.execute(
                            "UPDATE vi_requests SET network_ms=$2 WHERE id=$1",
                            ident,
                            trace["network_ms"],
                        )
                    )
            finally:
                # Закрытие выделенного соединения освобождает lock и при отмене.
                loop.run(conn.close(timeout=3))
