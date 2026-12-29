"""Milestone 7's pass mark: a backup has been restored successfully."""
import gzip
import os

import httpx
import pytest
from sqlalchemy import text

from app import backup, storage
from app.db import organisation_session, sessions
from app.models import Base
from tests import files
from tests.conftest import PASSWORD, owner

LEASE, LEAVE = files.VARIED["simple.pdf"][0], files.word(files.nested_headings)


def everything():
    """What every table holds, apart from those that are left out on purpose."""
    with owner.connect() as connection:
        return {
            table: sorted(map(str, connection.execute(text(f"SELECT * FROM {table}")).all())) for table in backup.TABLES
        }


def lose_everything():
    for setting in ("DATABASE_URL", "WORKER_DATABASE_URL"):
        sessions(setting).kw["bind"].dispose()
    with owner.begin() as connection:
        for [key] in connection.execute(text("SELECT storage_key FROM documents")).all():
            storage.delete(key)
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))


@pytest.fixture
def busy(api, acme, zenith, work):
    """Two organisations that have used every part of the app."""
    for account in (acme, zenith):
        api.delete(f"/v1/documents/{account.document_id}", headers=account.headers)  # it has no file behind it
        account.upload(api, "Lease.pdf", LEASE, tags="rent")
        account.upload(api, "Leave.docx", LEAVE)
        work()
        account.reply = account.ask(api, "When is the rent due?").json()
        api.post("/v1/feedback", json={
            "message_id": account.reply["message_id"], "rating": -1, "comment": "Tab\there, line\nthere, \\N and ünï",
        }, headers=account.headers)
        api.post("/v1/search", json={"query": "maternity"}, headers=account.headers)
    acme.add_colleague(api, "editor")


def test_everything_comes_back_after_it_was_lost(api, acme, zenith, busy, tmp_path):
    before = everything()
    assert all(before[table] for table in backup.TABLES if table not in ("eval_runs", "saved_embeddings"))
    saved = backup.save(tmp_path / "backup")
    assert (saved["files"], saved["missing"]) == (4, [])

    lose_everything()
    backup.restore(tmp_path / "backup")
    assert everything() == before

    # People sign in again with their old password, and carry on.
    old = api.post("/v1/auth/refresh", json={"refresh_token": acme.tokens["refresh_token"]})
    assert old.status_code == 401
    signed_in = api.post("/v1/auth/login", json={"email": acme.email, "password": PASSWORD})
    acme.headers = {"Authorization": f"Bearer {signed_in.json()['access_token']}"}
    assert api.get("/readyz").status_code == 200
    documents = api.get("/v1/documents", headers=acme.headers).json()["items"]
    assert [document["filename"] for document in documents] == ["Leave.docx", "Lease.pdf"]
    link = api.get(f"/v1/documents/{documents[1]['id']}/file", headers=acme.headers).json()["url"]
    assert httpx.get(link).content == LEASE
    again = acme.ask(api, "And the deposit?", conversation_id=acme.reply["conversation_id"])
    assert again.json()["citations"]  # searches the restored passages, and adds to tables with counted rows
    found = api.post("/v1/search", json={"query": "maternity", "mode": "keyword"}, headers=acme.headers).json()["results"]
    assert found  # the words to search by were worked out again

    # The organisations are still kept apart.
    theirs = api.get(f"/v1/documents/{documents[0]['id']}", headers=zenith.headers)
    assert theirs.status_code == 404
    with organisation_session(acme.org_id) as db:
        assert db.scalar(text("SELECT count(DISTINCT org_id) FROM chunks")) == 1


def test_every_table_is_saved_or_left_out_on_purpose():
    assert {*backup.TABLES, *backup.LEFT_OUT} == {table.name for table in Base.metadata.sorted_tables}


def test_a_database_in_use_is_never_overwritten(acme, tmp_path):
    backup.save(tmp_path / "backup")
    before = everything()
    with pytest.raises(SystemExit, match="isn't empty"):
        backup.restore(tmp_path / "backup")
    assert everything() == before


def test_a_document_without_its_file_is_mentioned(acme, tmp_path):
    assert backup.save(tmp_path / "backup")["missing"] == ["acme.pdf"]


def test_a_role_that_cannot_see_everything_saves_nothing(acme, tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_DATABASE_URL", os.environ["DATABASE_URL"])
    with owner.begin() as connection:
        connection.execute(text("GRANT SELECT ON alembic_version, eval_runs, rate_limits TO ekis_api"))
    with pytest.raises(Exception, match="row-level security"):
        backup.save(tmp_path / "backup")
    with pytest.raises(SystemExit, match="no finished backup"):
        backup.restore(tmp_path / "backup")


def test_a_backup_with_missing_rows_is_refused(acme, tmp_path):
    backup.save(tmp_path / "backup")
    users = tmp_path / "backup" / "tables" / "users.gz"
    users.write_bytes(gzip.compress(b""))
    lose_everything()
    with pytest.raises(SystemExit, match="users should have 1 rows"):
        backup.restore(tmp_path / "backup")
    with owner.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM organisations")) == 0  # all or nothing
    backup.command.upgrade(backup.migrations, "head")
