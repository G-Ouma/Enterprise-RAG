"""What the organisation's questions cost, how long they took and how they ended. For admins only.

It holds totals and never a question or an answer, because people's conversations are their own.
"""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import Date, Integer, case, cast, func, select

from app.auth import Admin, OrganisationDb
from app.config import daily_budget
from app.models import Feedback, Message, QueryRun, Spending
from app.security import now

router = APIRouter(tags=["usage"])


class Seconds(BaseModel):
    """Null when there were no answers."""

    median: float | None
    p95: float | None  # 95 of 100 took this long or less


class Outcomes(BaseModel):
    questions: int
    answered: int
    refused: int  # the documents didn't answer it
    failed: int  # something went wrong, or the person closed the page


class Day(Outcomes):
    day: date
    cost_usd: Decimal


class UsageOut(Outcomes):
    """Questions in deleted conversations only count towards the cost."""

    date_from: date
    date_to: date
    cost_usd: Decimal
    spent_today_usd: Decimal
    daily_limit_usd: Decimal
    answer_seconds: Seconds  # until the whole answer is on the screen
    checked_seconds: Seconds  # until it has been compared with its sources too
    warned: int  # answers with a statement that the sources don't clearly support
    unchecked: int  # answers that couldn't be compared with their sources
    helpful: int
    unhelpful: int
    days: list[Day]  # those with a question or a cost, the newest first


STATUSES = {"answered": "answered", "refused": "insufficient_evidence", "failed": "failed"}


@router.get("/usage")
def get_usage(member: Admin, db: OrganisationDb, days: Annotated[int, Query(ge=1, le=366)] = 30) -> UsageOut:
    """The last days by UTC, today included."""
    today = now().date()
    since = today - timedelta(days=days - 1)
    day = cast(func.timezone("UTC", QueryRun.created_at), Date)
    asked = (
        select(
            day.label("day"), Message.answer_status.label("status"), QueryRun.groundedness, QueryRun.total_ms,
            case(  # someone who waits for the check sees the answer only after it
                (QueryRun.config["wait_for_check"].as_boolean(), QueryRun.total_ms),
                else_=QueryRun.total_ms - func.coalesce(QueryRun.check_ms, 0),
            ).label("answer_ms"),
        )
        .join(Message, Message.id == QueryRun.message_id)  # leaves out searches, which have no answer
        .where(
            QueryRun.org_id == member.org_id,
            QueryRun.created_at >= datetime.combine(since, time(), timezone.utc),
        )
        .subquery()
    )
    outcomes = [
        func.count().label("questions"),
        *(func.count().filter(asked.c.status == status).label(name) for name, status in STATUSES.items()),
    ]
    ended = asked.c.status != "failed"

    def seconds(share: float, column) -> object:
        return cast(func.percentile_disc(share).within_group(column).filter(ended), Integer) / 1000.0

    totals = db.execute(select(
        *outcomes,
        func.count().filter(asked.c.groundedness < 1).label("warned"),
        func.count().filter(asked.c.status == "answered", asked.c.groundedness.is_(None)).label("unchecked"),
        seconds(0.5, asked.c.answer_ms).label("answer_median"), seconds(0.95, asked.c.answer_ms).label("answer_p95"),
        seconds(0.5, asked.c.total_ms).label("checked_median"), seconds(0.95, asked.c.total_ms).label("checked_p95"),
    ).select_from(asked)).one()._asdict()
    by_day = {row.day: row._asdict() for row in db.execute(select(asked.c.day, *outcomes).group_by(asked.c.day))}
    costs = dict(db.execute(
        select(Spending.day, Spending.cost_usd).where(Spending.org_id == member.org_id, Spending.day >= since)
    ).all())
    ratings = dict(db.execute(
        select(Feedback.rating, func.count())
        .join(QueryRun, QueryRun.message_id == Feedback.message_id)
        .where(Feedback.org_id == member.org_id, day >= since)
        .group_by(Feedback.rating)
    ).all())

    nothing = dict.fromkeys(Outcomes.model_fields, 0)
    return UsageOut(
        **totals, date_from=since, date_to=today, cost_usd=sum(costs.values(), Decimal(0)),
        spent_today_usd=costs.get(today, Decimal(0)), daily_limit_usd=daily_budget(),
        answer_seconds=Seconds(median=totals["answer_median"], p95=totals["answer_p95"]),
        checked_seconds=Seconds(median=totals["checked_median"], p95=totals["checked_p95"]),
        helpful=ratings.get(1, 0), unhelpful=ratings.get(-1, 0),
        days=[
            Day(**{**nothing, **by_day.get(each, {}), "day": each, "cost_usd": costs.get(each, Decimal(0))})
            for each in sorted({*by_day, *costs}, reverse=True)
        ],
    )
