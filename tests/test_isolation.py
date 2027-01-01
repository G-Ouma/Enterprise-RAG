"""Milestone 1's pass mark: organisation A gets nothing back when it asks for organisation B's records."""
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, select, text, update
from sqlalchemy.exc import DBAPIError

from app.db import SessionLocal, organisation_session
from app.models import Base, Document
from tests.conftest import owner

IDENTITY = {"organisations", "users", "memberships", "refresh_tokens", "invitations", "email_codes"}
NOT_CUSTOMER_DATA = {"eval_runs", "rate_limits", "service_counts", "worker_status"}


def test_asking_for_another_organisations_record_by_id_gets_nothing(api, acme, zenith):
    assert api.get(f"/v1/documents/{acme.document_id}", headers=acme.headers).status_code == 200

    theirs = api.get(f"/v1/documents/{zenith.document_id}", headers=acme.headers)
    unknown = api.get(f"/v1/documents/{uuid4()}", headers=acme.headers)
    assert theirs.status_code == unknown.status_code == 404
    for reply in (theirs, unknown):
        reply.json()["error"].pop("request_id")
    assert {**theirs.json()["error"], "request_id": 0} == {**unknown.json()["error"], "request_id": 0}


def test_lists_hold_only_your_own_records(api, acme, zenith):
    for account in (acme, zenith):
        items = api.get("/v1/documents", headers=account.headers).json()["items"]
        assert [item["id"] for item in items] == [account.document_id]


def test_the_database_hides_other_organisations_even_when_a_query_forgets_to_filter(acme, zenith):
    with organisation_session(acme.org_id) as db:
        assert [str(found) for found in db.scalars(select(Document.id))] == [acme.document_id]
        db.commit()  # the next transaction on this session must be limited too
        assert [str(found) for found in db.scalars(select(Document.id))] == [acme.document_id]


def test_with_no_organisation_set_nothing_is_visible(acme):
    with SessionLocal() as db:
        assert db.scalars(select(Document)).all() == []


def test_the_organisation_does_not_stick_to_a_reused_connection(acme):
    SessionLocal().get_bind().dispose()  # earlier tests may have left several connections, and this needs the same one
    with organisation_session(acme.org_id) as db:
        db.scalars(select(Document)).all()
        connection_id = db.scalar(text("SELECT pg_backend_pid()"))
    with SessionLocal() as db:
        assert db.scalar(text("SELECT pg_backend_pid()")) == connection_id
        assert db.scalars(select(Document)).all() == []


def test_another_organisations_rows_cannot_be_changed_or_deleted(acme, zenith):
    with organisation_session(acme.org_id) as db:
        assert db.execute(update(Document).where(Document.id == zenith.document_id).values(filename="x")).rowcount == 0
        assert db.execute(delete(Document).where(Document.id == zenith.document_id)).rowcount == 0


def test_a_row_cannot_be_added_or_moved_to_another_organisation(acme, zenith):
    row = dict(filename="x", mime_type="x", size_bytes=1, sha256="x", storage_key="x")
    with organisation_session(acme.org_id) as db:
        db.add(Document(org_id=zenith.org_id, **row))
        with pytest.raises(DBAPIError, match="row-level security"):
            db.flush()
    with organisation_session(acme.org_id) as db:
        with pytest.raises(DBAPIError, match="row-level security"):
            db.execute(update(Document).values(org_id=zenith.org_id))


def test_the_worker_role_is_limited_too(acme, zenith):
    with create_engine(os.environ["WORKER_DATABASE_URL"]).connect() as connection:
        count = text("SELECT count(*) FROM documents")
        assert connection.scalar(count) == 0
        connection.execute(text("SELECT set_config('app.org_id', :id, true)"), {"id": acme.org_id})
        assert connection.scalar(count) == 1
        with pytest.raises(DBAPIError, match="permission denied"):
            connection.execute(text("SELECT * FROM users"))


def test_every_customer_table_has_forced_row_level_security():
    """Fails when a later milestone adds a table and forgets its policy."""
    with owner.connect() as connection:
        rows = connection.execute(text("""
            SELECT relname, relrowsecurity AND relforcerowsecurity
                   AND EXISTS (SELECT FROM pg_policy WHERE polrelid = pg_class.oid) AS protected
            FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace
        """)).all()
    protected = {row.relname for row in rows if row.protected}
    assert {table.name for table in Base.metadata.sorted_tables} - IDENTITY - NOT_CUSTOMER_DATA == protected
