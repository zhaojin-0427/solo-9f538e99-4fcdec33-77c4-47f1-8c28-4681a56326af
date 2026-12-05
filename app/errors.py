"""业务冲突异常：HTTP 409，detail 为可直接阅读的中文信息，conflict 携带结构化上下文。"""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse


class ApiConflict(Exception):
    """同一标识已被先办成的一方取得（如寄件点+印号争用、重复贴号）。"""

    def __init__(self, message: str, **context: Any) -> None:
        super().__init__(message)
        self.message = message
        self.context = context


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiConflict)
    async def _handle_api_conflict(_: Request, exc: ApiConflict) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={"detail": exc.message, "conflict": exc.context},
        )
