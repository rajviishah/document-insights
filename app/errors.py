from typing import Any


class AppError(Exception):
    status_code = 500
    code = "internal_error"

    def __init__(self, message: str, *, details: Any = None, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details
        self.headers = headers


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"


class RateLimitExceeded(AppError):
    status_code = 429
    code = "rate_limited"


class UnsupportedFileType(AppError):
    status_code = 415
    code = "unsupported_media_type"


class FileTooLarge(AppError):
    status_code = 413
    code = "file_too_large"


class UnprocessableDocument(AppError):
    status_code = 422
    code = "unprocessable_document"
