"""Health checks, logs, error replies and paging."""
import io
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app import ai, db, main, storage
from app.config import jwt_secret
from app.db import problem_with_database
from app.logs import log
from app.main import app
from tests.conftest import PASSWORD, owner


@pytest.fixture
def log_output(api, acme):
    """Everything logged from here on."""
    output = io.StringIO()
    log.handlers[0].setStream(output)
    return output


def test_health_checks(api):
    assert api.get("/healthz").json() == {"status": "ok"}
    assert api.get("/readyz").json() == {"status": "ready"}


def test_the_gemini_client_is_there_before_the_first_question():
    """Made by several first questions at once, all but one of them would lose their connection."""
    ai.client.cache_clear()
    with TestClient(app):
        assert ai.client.cache_info().currsize == 1


def test_an_old_pgvector_is_noticed(api, monkeypatch):
    monkeypatch.setattr(db, "MIN_PGVECTOR", (99, 0))
    assert api.get("/healthz").status_code == 200
    reply = api.get("/readyz")
    assert reply.status_code == 503 and "too old" in reply.json()["error"]["message"]


def test_it_will_not_start_as_a_role_that_skips_row_level_security(monkeypatch):
    with Session(owner) as session:
        assert "skips row-level security" in problem_with_database(session)
    monkeypatch.setattr(main, "SessionLocal", lambda: Session(owner))
    with pytest.raises(RuntimeError, match="skips row-level security"), TestClient(app):
        pass


def test_a_short_secret_is_refused(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "short")
    with pytest.raises(RuntimeError, match="at least 32"):
        jwt_secret()


def test_a_key_pasted_as_the_storage_address_stops_the_start_and_stays_secret(monkeypatch):
    storage.client.cache_clear()
    monkeypatch.setenv("S3_ENDPOINT_URL", "pasted_secret_key")
    with pytest.raises(RuntimeError, match="S3_ENDPOINT_URL must be a web address") as error, TestClient(app):
        pass
    assert "pasted_secret_key" not in str(error.value)


def test_a_database_outage_is_a_503(api, monkeypatch):
    nowhere = create_engine("postgresql+psycopg://x:x@localhost:1/x", connect_args={"connect_timeout": 1})
    monkeypatch.setattr(db, "sessions", lambda setting: sessionmaker(nowhere))
    assert api.get("/readyz").json()["error"]["code"] == "database_unavailable"
    assert api.get("/healthz").status_code == 200


def test_every_error_has_the_same_shape(api, acme):
    replies = {
        404: api.get("/nowhere"), 405: api.post("/healthz"), 401: api.get("/v1/documents"),
        422: api.get("/v1/documents/not-an-id", headers=acme.headers),
    }
    for status, reply in replies.items():
        assert reply.status_code == status
        assert set(reply.json()["error"]) == {"code", "message", "request_id"}
        assert reply.json()["error"]["request_id"] == reply.headers["x-request-id"]


def test_a_crash_is_logged_but_not_shown(api, acme, log_output, monkeypatch):
    def crash(*_):
        raise ValueError("a private detail")

    monkeypatch.setattr("app.documents.find_document", crash)
    reply = api.get(f"/v1/documents/{acme.document_id}", headers=acme.headers)
    assert reply.status_code == 500 and "private detail" not in reply.text
    lines = [json.loads(line) for line in log_output.getvalue().splitlines()]
    crashed = [line for line in lines if line["request_id"] == reply.headers["x-request-id"]]
    assert "a private detail" in crashed[0]["error"]
    assert crashed[1]["status"] == 500


def test_the_log_says_who_and_what_but_no_secrets(api, acme, log_output):
    api.get("/v1/documents?cursor=", headers=acme.headers)
    api.post("/v1/auth/login", json={"email": acme.email, "password": PASSWORD})
    output = log_output.getvalue()
    line = json.loads(output.splitlines()[0])
    assert (line["path"], line["status"], line["org_id"]) == ("/v1/documents", 200, acme.org_id)
    assert line["ms"] > 0
    for secret in (PASSWORD, acme.tokens["access_token"], "cursor"):
        assert secret not in output


def test_paging_visits_every_document_once(api, acme):
    added = {acme.document_id} | {acme.add_document(f"{n}.pdf") for n in range(6)}
    seen, cursor = [], None
    for _ in range(4):
        page = api.get("/v1/documents", params={"limit": 3, "cursor": cursor}, headers=acme.headers).json()
        seen += [item["id"] for item in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == 7 and set(seen) == added


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "cursor=nonsense", "cursor=%F0%9F%98%80"])
def test_bad_paging_is_refused(api, acme, query):
    assert api.get(f"/v1/documents?{query}", headers=acme.headers).status_code == 422
