"""Lists come a page at a time, newest first. The cursor says where the last page ended."""
import base64
from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, and_, or_

from app.errors import ApiError


def make_cursor(moment: datetime, row_id: UUID) -> str:
    return base64.urlsafe_b64encode(f"{moment.isoformat()}|{row_id}".encode()).decode()


def after(cursor: str, moment_column, id_column) -> ColumnElement[bool]:
    """What a row on the next page has to fulfil, when sorted by moment (newest first) and then by ID."""
    try:
        moment, row_id = base64.urlsafe_b64decode(cursor).decode().split("|")
        moment, row_id = datetime.fromisoformat(moment), UUID(row_id)
        if moment.tzinfo is None:
            raise ValueError
    except ValueError:
        raise ApiError(422, "invalid_field", "cursor: use the next_cursor from the last page.") from None
    return or_(moment_column < moment, and_(moment_column == moment, id_column > row_id))
