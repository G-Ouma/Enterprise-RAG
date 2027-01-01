"""What each organisation spends a day, and who may still ask or upload."""
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import Depends
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.auth import CurrentMember, Editor, Member, check_confirmed
from app.config import EMBEDDING_PRICE, QUESTIONS_PER_MEMBER, UPLOADS_PER_MEMBER, daily_budget
from app.db import organisation_session
from app.limits import limit, too_many
from app.models import Spending
from app.security import now


def add_spending(db: Session, org_id: UUID, cost: Decimal) -> None:
    """The caller commits."""
    if cost:
        new = insert(Spending).values(org_id=org_id, day=now().date(), cost_usd=cost)
        db.execute(new.on_conflict_do_update(
            index_elements=[Spending.org_id, Spending.day], set_={"cost_usd": Spending.cost_usd + new.excluded.cost_usd}
        ))


def embedding_cost(tokens: int) -> Decimal:
    return tokens * EMBEDDING_PRICE / 1_000_000


def over_budget(db: Session, org_id: UUID) -> bool:
    today = db.get(Spending, (org_id, now().date()))
    return bool(today) and today.cost_usd >= daily_budget()


def check_budget(org_id: UUID) -> None:
    """A question's cost is only known once it's answered, so the last ones of a day can go slightly over."""
    with organisation_session(org_id) as db:
        over = over_budget(db, org_id)
    if over:
        midnight = datetime.combine(now().date() + timedelta(days=1), time(), timezone.utc)
        raise too_many("daily_limit_reached", "Your organisation has used up its limit for today.", midnight)


def may_search(member: CurrentMember) -> Member:
    check_confirmed(member)
    limit("question", member.user_id, QUESTIONS_PER_MEMBER)
    return member


def may_ask(member: Annotated[Member, Depends(may_search)]) -> Member:
    check_budget(member.org_id)
    return member


def may_upload(member: Editor) -> Member:
    check_confirmed(member)
    limit("upload", member.user_id, UPLOADS_PER_MEMBER)
    check_budget(member.org_id)
    return member


Searcher = Annotated[Member, Depends(may_search)]
Asker = Annotated[Member, Depends(may_ask)]
Uploader = Annotated[Member, Depends(may_upload)]
