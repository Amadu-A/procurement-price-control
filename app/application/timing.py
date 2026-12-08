# app/application/timing.py
"""Единое измерение длительности асинхронных операций без записи аргументов и результатов."""

import logging
from collections.abc import Awaitable, Callable
from functools import wraps
from time import perf_counter


def timed[**P, R](operation: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Регистрирует одно событие с монотонной длительностью и статусом операции."""

    @wraps(operation)
    async def measured(*args: P.args, **kwargs: P.kwargs) -> R:
        start = perf_counter()
        status = "error"
        try:
            result = await operation(*args, **kwargs)
            status = "success"
            return result
        finally:
            logging.getLogger(operation.__module__).info(
                "operation_timing",
                extra={
                    "event": "operation_timing",
                    "operation": operation.__qualname__,
                    "status": status,
                    "duration_ms": round((perf_counter() - start) * 1000),
                },
            )

    return measured
