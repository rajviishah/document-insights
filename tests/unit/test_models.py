import pytest
from pydantic import ValidationError

from app.config import Settings
from app.models.document import DocumentCreate, Page, UploadForm


def test_document_create_strips_title():
    doc = DocumentCreate(user_id="user_1", title="  Report  ", content="text")
    assert doc.title == "Report"


@pytest.mark.parametrize(
    "payload",
    [
        {"user_id": "", "title": "t", "content": "c"},
        {"user_id": "has space", "title": "t", "content": "c"},
        {"user_id": "../etc", "title": "t", "content": "c"},
        {"user_id": "u" * 65, "title": "t", "content": "c"},
        {"user_id": "u", "title": "   ", "content": "c"},
        {"user_id": "u", "title": "t" * 201, "content": "c"},
        {"user_id": "u", "title": "t", "content": "   \n "},
        {"user_id": "u", "title": "t", "content": "c", "unexpected": 1},
        {"user_id": "u", "title": "t"},
    ],
)
def test_document_create_rejects_bad_input(payload):
    with pytest.raises(ValidationError):
        DocumentCreate.model_validate(payload)


def test_upload_form_title_optional():
    assert UploadForm(user_id="alice@example.com").title is None


def test_page_math():
    page = Page[int].build(items=[1, 2], page=2, page_size=2, total=5)
    assert page.total_pages == 3
    assert Page[int].build(items=[], page=1, page_size=20, total=0).total_pages == 0


def test_settings_reject_stale_timeout_shorter_than_job():
    with pytest.raises(ValidationError):
        Settings(worker_max_delay_seconds=30, worker_stale_after_seconds=20)
    with pytest.raises(ValidationError):
        Settings(worker_min_delay_seconds=40, worker_max_delay_seconds=30)
