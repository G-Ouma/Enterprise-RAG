"""Every error leaves the API in one shape: {"error": {"code", "message", "request_id"}}."""
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException

from app.logs import log, request_id
from app.storage import StorageUnavailable


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def error_response(status: int, code: str, message: str, headers: dict | None = None) -> JSONResponse:
    body = {"error": {"code": code, "message": message, "request_id": request_id.get()}}
    return JSONResponse(body, status_code=status, headers=headers)


def add_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    def known(request: Request, error: ApiError):
        headers = {"WWW-Authenticate": "Bearer"} if error.status == 401 else None
        return error_response(error.status, error.code, error.message, headers)

    @app.exception_handler(HTTPException)
    def from_framework(request: Request, error: HTTPException):
        code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code, "http_error")
        return error_response(error.status_code, code, str(error.detail), error.headers)

    @app.exception_handler(RequestValidationError)
    def invalid(request: Request, error: RequestValidationError):
        first = error.errors()[0]
        field = ".".join(str(part) for part in first["loc"][1:]) or "request"
        return error_response(422, "invalid_field", f"{field}: {first['msg']}")

    @app.exception_handler(OperationalError)
    def database_down(request: Request, error: OperationalError):
        log.error("database unavailable", exc_info=error)
        return error_response(503, "database_unavailable", "The database is unavailable. Try again shortly.")

    @app.exception_handler(StorageUnavailable)
    def storage_down(request: Request, error: StorageUnavailable):
        log.error("file storage unavailable", exc_info=error)
        return error_response(503, "storage_unavailable", "File storage is unavailable. Try again shortly.")
