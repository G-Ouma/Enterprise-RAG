"""How often a person may do something, and how much an organisation may spend a day."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text, update

from app import config, limits, security, spending
from app.db import SessionLocal, organisation_session
from app.errors import ApiError
from app.models import QueryRun, RateLimit, Spending
from tests import files
from tests.conftest import PASSWORD, owner

LEASE = files.VARIED["simple.pdf"][0]


def sign_in(api, email, password=PASSWORD, **headers):
    return api.post("/v1/auth/login", json={"email": email, "password": password}, headers=headers)


def refused(reply, code="rate_limited"):
    assert reply.status_code == 429, reply.text
    assert reply.json()["error"]["code"] == code
    return int(reply.headers["Retry-After"])


def let_time_pass():
    with SessionLocal() as db:
        db.execute(update(RateLimit).values(resets_at=security.now() - timedelta(seconds=1)))
        db.commit()


def spend(account, amount, day=None):
    with owner.begin() as connection:
        connection.execute(text("INSERT INTO spending VALUES (:org, :day, :amount)"), {
            "org": account.org_id, "day": day or security.now().date(), "amount": amount,
        })


def spent(account):
    with organisation_session(account.org_id) as db:
        return db.scalar(select(Spending.cost_usd)) or 0


# --- Counting ---

def test_a_count_starts_again_after_its_time():
    for _ in range(2):
        for _ in range(3):
            limits.limit("test", "me", (3, 60))
        with pytest.raises(ApiError) as error:
            limits.limit("test", "me", (3, 60))
        assert 0 < error.value.retry_after <= 60
        limits.limit("test", "someone else", (3, 60))
        let_time_pass()
    limits.limit("test", "a third person", (3, 60))
    with SessionLocal() as db:
        assert len(db.scalars(select(RateLimit)).all()) == 1  # the ended ones are cleared away


def test_many_at_the_same_moment_are_all_counted():
    def attempt(_):
        try:
            limits.limit("test", "me", (5, 60))
            return True
        except ApiError:
            return False

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(attempt, range(20))) == 5


def test_the_wait_is_given_in_words():
    for seconds, words in ((1, "1 second."), (40, "40 seconds."), (61, "2 minutes."), (3601, "2 hours.")):
        error = limits.too_many("x", "Stop.", security.now() + timedelta(seconds=seconds))
        assert error.message == f"Stop. Try again in {words}"


# --- Signing in ---

def test_guessing_a_password_is_stopped(api, acme):
    most, seconds = config.SIGN_INS_PER_EMAIL
    for _ in range(most):
        assert sign_in(api, acme.email, "wrong").status_code == 401
    assert 0 < refused(sign_in(api, acme.email)) <= seconds  # even the right one, or a guess could still be confirmed
    assert sign_in(api, "someone@else.example", "wrong").status_code == 401
    let_time_pass()
    assert sign_in(api, acme.email).status_code == 200


def test_signing_in_starts_the_count_again(api, acme):
    for _ in range(3):
        for _ in range(config.SIGN_INS_PER_EMAIL[0] - 1):
            sign_in(api, acme.email, "wrong")
        assert sign_in(api, acme.email).status_code == 200


def test_one_address_cannot_try_many_accounts(api, monkeypatch):
    monkeypatch.setattr("app.auth.SIGN_INS_PER_ADDRESS", (3, 60))
    monkeypatch.setenv("CLIENT_ADDRESS_HEADER", "CF-Connecting-IP")
    for number in range(3):
        assert sign_in(api, f"{number}@acme.example", **{"CF-Connecting-IP": "203.0.113.1"}).status_code == 401
    refused(sign_in(api, "x@acme.example", **{"CF-Connecting-IP": "203.0.113.1"}))
    assert sign_in(api, "x@acme.example", **{"CF-Connecting-IP": "203.0.113.2"}).status_code == 401


def test_a_made_up_address_is_ignored_unless_the_host_sets_it(api, monkeypatch):
    monkeypatch.setattr("app.auth.SIGN_INS_PER_ADDRESS", (1, 60))
    assert sign_in(api, "x@acme.example", **{"CF-Connecting-IP": "203.0.113.1"}).status_code == 401
    refused(sign_in(api, "x@acme.example", **{"CF-Connecting-IP": "203.0.113.2"}))


def test_one_address_cannot_create_many_organisations(api, monkeypatch):
    monkeypatch.setattr("app.auth.SIGN_UPS_PER_ADDRESS", (1, 60))
    replies = [
        api.post("/v1/auth/register", json={"organisation_name": "x", "email": f"{n}@x.example", "password": PASSWORD})
        for n in range(2)
    ]
    assert replies[0].status_code == 201
    refused(replies[1])


# --- Questions and files ---

def test_questions_are_limited_per_person(api, acme, gemini):
    colleague = acme.add_colleague(api)
    for number in range(config.QUESTIONS_PER_MEMBER[0]):
        reply = acme.ask(api, "When?") if number % 2 else api.post(
            "/v1/search", json={"query": "When?"}, headers=acme.headers
        )
        assert reply.status_code == 200
    refused(acme.ask(api, "When?"))
    refused(api.post("/v1/search", json={"query": "When?"}, headers=acme.headers))
    assert api.post("/v1/search", json={"query": "When?"}, headers=colleague.headers).status_code == 200


def test_uploads_are_limited_per_person(api, acme, monkeypatch):
    monkeypatch.setattr("app.spending.UPLOADS_PER_MEMBER", (1, 60))
    assert acme.upload(api, "a.pdf", LEASE).status_code == 202
    refused(acme.upload(api, "b.pdf", LEASE))
    refused(api.post(f"/v1/documents/{acme.document_id}/reprocess", headers=acme.headers))


def test_what_is_spent_is_added_up_and_outlives_the_conversation(api, acme, zenith, work):
    acme.upload(api, "Lease.pdf", LEASE)
    work()
    files_cost = spent(acme)
    assert 0 < files_cost < Decimal("0.001")

    conversation = acme.ask(api, "When is the rent due?").json()["conversation_id"]
    with organisation_session(acme.org_id) as db:
        question_cost = db.scalar(select(QueryRun.cost_usd))
    assert question_cost > 0
    api.delete(f"/v1/conversations/{conversation}", headers=acme.headers)
    assert spent(acme) == files_cost + question_cost
    assert spent(zenith) == 0


def test_a_repeat_costs_nothing(api, acme, work):
    document = acme.upload(api, "Lease.pdf", LEASE).json()["document_id"]
    work()
    before = spent(acme)
    api.post(f"/v1/documents/{document}/reprocess", headers=acme.headers)
    work()
    assert spent(acme) == before


def test_an_organisation_stops_at_its_daily_limit(api, acme, zenith, gemini, monkeypatch):
    monkeypatch.setenv("DAILY_BUDGET_USD", "0.50")
    spend(acme, "0.49")
    spend(zenith, "5", day=security.now().date() - timedelta(days=1))
    assert acme.ask(api, "When?").status_code == zenith.ask(api, "When?").status_code == 200

    spend_more = text("UPDATE spending SET cost_usd = 0.5 WHERE org_id = :org")
    with owner.begin() as connection:
        connection.execute(spend_more, {"org": acme.org_id})
    assert 0 < refused(acme.ask(api, "When?"), "daily_limit_reached") <= 24 * 3600
    refused(acme.upload(api, "Lease.pdf", LEASE), "daily_limit_reached")
    assert zenith.ask(api, "When?").status_code == 200
    # What costs next to nothing still works.
    assert api.get("/v1/documents", headers=acme.headers).status_code == 200
    assert api.post("/v1/search", json={"query": "When?"}, headers=acme.headers).status_code == 200


def test_waiting_files_stop_at_the_limit_too(api, acme, gemini, work, monkeypatch):
    document = acme.upload(api, "Lease.pdf", LEASE).json()["document_id"]
    spend(acme, config.daily_budget())
    work()
    status = acme.status(api, document)
    assert (status["status"], status["error"]["code"]) == ("failed", "daily_limit_reached")
    assert gemini.texts == []

    monkeypatch.setenv("DAILY_BUDGET_USD", "2")  # or the next day
    api.post(f"/v1/documents/{document}/reprocess", headers=acme.headers)
    work()
    assert acme.status(api, document)["status"] == "ready"


def test_spending_at_the_same_moment_is_not_lost(acme):
    def add(_):
        with organisation_session(acme.org_id) as db:
            spending.add_spending(db, acme.org_id, Decimal("0.01"))
            db.commit()

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(add, range(20)))
    assert spent(acme) == Decimal("0.2")


@pytest.mark.parametrize("value", ["free", "-1", "1,5", "NaN"])
def test_a_budget_must_be_an_amount(monkeypatch, value):
    monkeypatch.setenv("DAILY_BUDGET_USD", value)
    with pytest.raises(RuntimeError, match="DAILY_BUDGET_USD"):
        config.daily_budget()
