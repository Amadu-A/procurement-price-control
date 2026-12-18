# app/application/kimi_port.py
"""Результат отказа провайдера без текста внешней ошибки и заголовков."""


class KimiError(Exception):
    def __init__(
        self, code: str, message: str, *, retry_after: int = 0, metrics: dict | None = None
    ):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after
        self.metrics = metrics or {}
