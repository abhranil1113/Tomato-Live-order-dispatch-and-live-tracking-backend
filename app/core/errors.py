import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from starlette.exceptions import HTTPException as StarletteHTTPException


def _error(code: str, message: str, details=None, request_id: str | None = None):
    return {"error": {"code": code, "message": message, "details": details, "request_id": request_id}}


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException):
        code = "HTTP_ERROR"
        if exc.status_code == 401:
            code = "UNAUTHENTICATED"
        elif exc.status_code == 403:
            code = "FORBIDDEN"
        elif exc.status_code == 404:
            code = "NOT_FOUND"
        elif exc.status_code == 409:
            code = "CONFLICT"
        elif exc.status_code == 429:
            code = "RATE_LIMITED"
        message = exc.detail if isinstance(exc.detail, str) else "Request failed"
        return JSONResponse(
            status_code=exc.status_code,
            content=_error(code, message, exc.detail if not isinstance(exc.detail, str) else None, getattr(request.state, "request_id", None)),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content=_error("VALIDATION_ERROR", "Request validation failed", jsonable_encoder(exc.errors()), getattr(request.state, "request_id", None)),
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception):
        # Keep diagnostics in server logs; never leak SQL details to clients.
        logging.getLogger("tomato-live").exception("Unhandled request error", exc_info=exc)
        return JSONResponse(
            status_code=500,
            content=_error("INTERNAL_ERROR", "An unexpected error occurred", None, getattr(request.state, "request_id", None)),
        )
