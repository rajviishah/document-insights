from typing import Annotated

from fastapi import APIRouter, Path, Query

from app.api.deps import DocumentServiceDep
from app.models.document import USER_ID_PATTERN, DocumentListItem, DocumentStatus, Page
from app.models.errors import error_responses

router = APIRouter(prefix="/users", tags=["users"])


@router.get(
    "/{user_id}/documents",
    response_model=Page[DocumentListItem],
    responses=error_responses(422),
    summary="List a user's documents, newest first",
)
async def list_user_documents(
    user_id: Annotated[str, Path(pattern=USER_ID_PATTERN)],
    service: DocumentServiceDep,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    status: DocumentStatus | None = None,
) -> Page[DocumentListItem]:
    records, total = await service.list_for_user(user_id, status=status, page=page, page_size=page_size)
    return Page[DocumentListItem].build(
        items=[DocumentListItem.from_record(r) for r in records],
        page=page,
        page_size=page_size,
        total=total,
    )
