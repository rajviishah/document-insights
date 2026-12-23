from typing import Any

from pydantic import BaseModel


class ErrorBody(BaseModel):
    code: str
    message: str
    details: Any = None


class ErrorResponse(BaseModel):
    error: ErrorBody


def error_responses(*codes: int) -> dict[int | str, dict[str, Any]]:
    descriptions = {
        404: "Not found",
        413: "File too large",
        415: "Unsupported file or content type",
        422: "Validation error",
        429: "Too many active documents for this user",
        503: "Dependency unavailable",
    }
    return {code: {"model": ErrorResponse, "description": descriptions[code]} for code in codes}
