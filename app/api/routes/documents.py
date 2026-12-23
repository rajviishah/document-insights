import asyncio
from pathlib import PurePath

from fastapi import APIRouter, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from app.api.deps import DocumentServiceDep, SettingsDep
from app.config import Settings
from app.errors import FileTooLarge, UnprocessableDocument, UnsupportedFileType
from app.models.document import (
    USER_ID_PATTERN,
    DocumentCreate,
    DocumentOut,
    NewDocument,
    SubmitResponse,
    UploadForm,
)
from app.models.errors import error_responses
from app.services.extraction import SUPPORTED_EXTENSIONS, extract_text, normalize_text

router = APIRouter(prefix="/documents", tags=["documents"])

# The handler reads the body itself (to accept either a file upload or JSON), so
# FastAPI can't infer the request schema. Describe both variants for the docs.
_SUBMIT_OPENAPI = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["user_id", "file"],
                    "properties": {
                        "user_id": {"type": "string", "pattern": USER_ID_PATTERN},
                        "title": {
                            "type": "string",
                            "maxLength": 200,
                            "description": "Defaults to the file name without its extension.",
                        },
                        "file": {
                            "type": "string",
                            "format": "binary",
                            "description": f"One of: {', '.join(SUPPORTED_EXTENSIONS)}",
                        },
                    },
                }
            },
            "application/json": {"schema": DocumentCreate.model_json_schema()},
        },
    }
}

# Form fields other than the file are tiny; cap them so a huge text field can't be smuggled in.
_MAX_FORM_FIELD_BYTES = 4 * 1024
# Multipart framing and the other form fields add a little on top of the file itself.
_MULTIPART_OVERHEAD_BYTES = 64 * 1024


@router.post(
    "",
    status_code=201,
    response_model=SubmitResponse,
    responses=error_responses(413, 415, 422, 429),
    openapi_extra=_SUBMIT_OPENAPI,
    summary="Upload a document for summarization",
)
async def submit_document(
    request: Request,
    response: Response,
    service: DocumentServiceDep,
    settings: SettingsDep,
) -> SubmitResponse:
    content_type = request.headers.get("content-type", "").lower()
    if content_type.startswith("multipart/form-data"):
        _check_content_length(request, settings.max_upload_bytes + _MULTIPART_OVERHEAD_BYTES)
        new = await _read_upload(request, settings)
    elif content_type.startswith("application/json"):
        _check_content_length(request, settings.max_upload_bytes)
        new = await _read_json(request, settings)
    else:
        raise UnsupportedFileType("Send multipart/form-data with a 'file' field, or an application/json body")

    record = await service.submit(new)
    response.headers["Location"] = f"/documents/{record.id}"
    return SubmitResponse(
        document_id=str(record.id),
        status=record.status,
        summary=record.summary,
        created_at=record.created_at,
    )


@router.get(
    "/{document_id}",
    response_model=DocumentOut,
    responses=error_responses(404),
    summary="Get a document's status and, once completed, its summary",
)
async def get_document(document_id: str, service: DocumentServiceDep) -> DocumentOut:
    return DocumentOut.from_record(await service.get(document_id))


def _check_content_length(request: Request, limit: int) -> None:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise FileTooLarge(f"Request body exceeds the {limit} byte limit")


async def _read_upload(request: Request, settings: Settings) -> NewDocument:
    async with request.form(max_files=1, max_fields=10, max_part_size=_MAX_FORM_FIELD_BYTES) as form:
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or not upload.filename:
            raise RequestValidationError(
                [{"type": "missing", "loc": ("body", "file"), "msg": "A file upload is required", "input": None}]
            )

        fields = _validate(UploadForm, {"user_id": form.get("user_id"), "title": form.get("title") or None})

        # Read one byte past the limit so we can tell "exactly at limit" from "over".
        data = await upload.read(settings.max_upload_bytes + 1)
        extracted = await asyncio.to_thread(
            extract_text,
            data,
            upload.filename,
            upload.content_type,
            max_bytes=settings.max_upload_bytes,
            max_chars=settings.max_content_chars,
        )

    return NewDocument(
        user_id=fields.user_id,
        title=fields.title or PurePath(extracted.filename).stem[:200] or extracted.filename,
        content=extracted.text,
        filename=extracted.filename,
        mime_type=extracted.mime_type,
        size_bytes=extracted.size_bytes,
    )


async def _read_json(request: Request, settings: Settings) -> NewDocument:
    body = await request.body()
    if len(body) > settings.max_upload_bytes:
        raise FileTooLarge(f"Request body exceeds the {settings.max_upload_bytes} byte limit")

    payload = _validate_json(body)
    content = normalize_text(payload.content)
    if len(content) > settings.max_content_chars:
        raise UnprocessableDocument(f"content exceeds {settings.max_content_chars} characters")

    return NewDocument(user_id=payload.user_id, title=payload.title, content=content)


def _validate(model: type[UploadForm], data: dict) -> UploadForm:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise RequestValidationError(_body_errors(exc)) from exc


def _validate_json(body: bytes) -> DocumentCreate:
    try:
        return DocumentCreate.model_validate_json(body)
    except ValidationError as exc:
        raise RequestValidationError(_body_errors(exc)) from exc


def _body_errors(exc: ValidationError) -> list[dict]:
    # Match FastAPI's own format: locations prefixed with "body", no exception objects in ctx.
    return [
        {"type": e["type"], "loc": ("body", *e["loc"]), "msg": e["msg"], "input": e.get("input")}
        for e in exc.errors(include_url=False)
    ]
