"""Milestone 2's pass mark: 20 varied files finish without manual help, a repeat upload creates no new chunks, and a
scanned PDF fails with a clear reason."""
import threading
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select, text, update

from app import ai, extract, limits, storage, worker
from app.db import organisation_session
from app.models import Chunk, Document, IngestionJob, SavedEmbedding
from tests import files
from tests.conftest import owner

SIMPLE = files.VARIED["simple.pdf"][0]


def chunks_of(account, document_id):
    with organisation_session(account.org_id) as db:
        return db.scalars(select(Chunk).where(Chunk.document_id == document_id).order_by(Chunk.chunk_index)).all()


def make_due():
    """Skip the wait before a retry."""
    with owner.begin() as connection:
        connection.execute(text("UPDATE ingestion_jobs SET run_after = now() WHERE status = 'queued'"))


# --- The pass mark ---

def test_twenty_varied_files_finish_without_help(api, acme, work):
    assert len(files.VARIED) == 20
    uploaded = {}
    for name, (content, _) in files.VARIED.items():
        reply = acme.upload(api, name, content)
        assert (reply.status_code, reply.json()["status"]) == (202, "queued"), name
        uploaded[name] = reply.json()["document_id"]
    work()
    for name, document_id in uploaded.items():
        assert acme.status(api, document_id)["status"] == "ready", name
        found = chunks_of(acme, document_id)
        content = " ".join(" ".join(chunk.content for chunk in found).split())
        assert files.VARIED[name][1] in content, name
        for chunk in found:
            if name.endswith(".pdf"):
                assert chunk.page_start and chunk.page_end and not chunk.section_path
            else:
                assert not chunk.page_start and not chunk.page_end


def test_a_repeat_upload_creates_nothing_new(api, acme, work, gemini):
    first = acme.upload(api, "a.pdf", SIMPLE).json()
    work()
    before, embedded = [chunk.id for chunk in chunks_of(acme, first["document_id"])], len(gemini.texts)
    again = acme.upload(api, "renamed.pdf", SIMPLE)
    assert again.status_code == 200
    assert again.json() == {
        "document_id": first["document_id"], "job_id": None, "status": "ready", "duplicate": True,
    }
    work()
    assert [chunk.id for chunk in chunks_of(acme, first["document_id"])] == before
    assert len(gemini.texts) == embedded


def test_a_scanned_pdf_fails_with_a_clear_reason(api, acme, work):
    document_id = acme.upload(api, "scan.pdf", files.scan()).json()["document_id"]
    work()
    assert acme.status(api, document_id) == {
        "document_id": document_id, "status": "failed", "stage": "extracting", "attempts": 1,
        "error": {"code": "no_extractable_text", "message": extract.FAILURES["no_extractable_text"]},
    }


# --- Uploading ---

def test_details_are_saved(api, acme, work):
    reply = acme.upload(api, "C:\\Users\\me\\Lease.pdf", SIMPLE, document_date="2026-03-01", tags=["HR", " hr ", "Legal"])
    work()
    saved = api.get(f"/v1/documents/{reply.json()['document_id']}", headers=acme.headers).json()
    assert (saved["filename"], saved["document_date"], saved["tags"]) == ("Lease.pdf", "2026-03-01", ["hr", "legal"])
    assert (saved["page_count"], saved["size_bytes"], saved["status"]) == (1, len(SIMPLE), "ready")


def test_wrong_files_are_refused(api, acme, monkeypatch):
    for name, content in [("a.txt", b"hello"), ("fake.pdf", b"hello"), ("fake.docx", SIMPLE)]:
        reply = acme.upload(api, name, content)
        assert (reply.status_code, reply.json()["error"]["code"]) == (415, "unsupported_file")
    monkeypatch.setattr("app.documents.MAX_FILE_BYTES", 10)
    assert acme.upload(api, "a.pdf", SIMPLE).status_code == 413


def test_a_huge_body_is_refused_before_it_is_read(api, monkeypatch):
    monkeypatch.setattr(limits, "MAX_BODY", 1000)
    declared = api.post("/v1/documents/upload", content=b"x" * 1001)
    assert (declared.status_code, declared.json()["error"]["code"]) == (413, "file_too_large")

    sent = []

    def pieces():
        for _ in range(100):
            sent.append(1)
            yield b"x" * 100

    in_pieces = api.post("/v1/auth/login", content=pieces(), headers={"Content-Type": "application/json"})
    assert in_pieces.status_code == 413


def test_viewers_read_but_do_not_change(api, acme):
    acme.set_role("viewer")
    path = f"/v1/documents/{acme.document_id}"
    assert acme.upload(api, "a.pdf", SIMPLE).status_code == 403
    assert api.post(f"{path}/reprocess", headers=acme.headers).status_code == 403
    assert api.delete(path, headers=acme.headers).status_code == 403
    assert api.get(f"{path}/status", headers=acme.headers).status_code == 200
    acme.set_role("editor")
    assert acme.upload(api, "a.pdf", SIMPLE).status_code == 202


def test_two_people_uploading_the_same_file_at_once_get_one_document(api, acme, monkeypatch):
    first = acme.upload(api, "a.pdf", SIMPLE).json()
    saved = []
    real_save, real_scalar = storage.save, documents_scalar()
    monkeypatch.setattr(storage, "save", lambda key, *rest: (saved.append(key), real_save(key, *rest)))
    with monkeypatch.context() as patch:
        patch.setattr("sqlalchemy.orm.Session.scalar", real_scalar)  # the first look finds nothing, as in a race
        second = acme.upload(api, "a.pdf", SIMPLE)
    assert (second.status_code, second.json()["document_id"]) == (200, first["document_id"])
    with pytest.raises(storage.FileMissing):
        storage.load(saved[0])  # the spare copy was cleaned up


def documents_scalar():
    from sqlalchemy.orm import Session

    real, looked = Session.scalar, []

    def scalar(self, statement, *args, **kwargs):
        if "documents.sha256 =" in str(statement) and not looked:
            looked.append(1)
            return None
        return real(self, statement, *args, **kwargs)

    return scalar


# --- Isolation ---

def test_other_organisations_cannot_reach_a_document_by_any_path(api, acme, zenith, work):
    document_id = acme.upload(api, "a.pdf", SIMPLE).json()["document_id"]
    work()
    path = f"/v1/documents/{document_id}"
    replies = [
        api.get(path, headers=zenith.headers), api.get(f"{path}/status", headers=zenith.headers),
        api.get(f"{path}/file", headers=zenith.headers), api.post(f"{path}/reprocess", headers=zenith.headers),
        api.delete(path, headers=zenith.headers),
    ]
    assert [reply.status_code for reply in replies] == [404] * 5
    with organisation_session(zenith.org_id) as db:
        assert db.scalar(select(func.count()).select_from(Chunk)) == 0
        assert db.scalar(select(func.count()).select_from(IngestionJob)) == 0
    assert len(chunks_of(acme, document_id)) == 1


def test_the_same_file_in_two_organisations_is_two_documents(api, acme, zenith):
    ours, theirs = acme.upload(api, "a.pdf", SIMPLE), zenith.upload(api, "a.pdf", SIMPLE)
    assert ours.status_code == theirs.status_code == 202
    assert ours.json()["document_id"] != theirs.json()["document_id"]


# --- Opening, processing again and deleting ---

def test_the_link_opens_the_original_and_needs_its_signature(api, acme):
    document_id = acme.upload(api, "Mkataba wa kazi.pdf", SIMPLE).json()["document_id"]
    link = api.get(f"/v1/documents/{document_id}/file", headers=acme.headers).json()
    assert link["expires_in"] == 300 and "X-Amz-Expires=300" in link["url"]
    opened = httpx.get(link["url"])
    assert opened.content == SIMPLE
    assert opened.headers["content-disposition"] == "inline; filename*=UTF-8''Mkataba%20wa%20kazi.pdf"


def test_processing_again_replaces_the_chunks(api, acme, work):
    document_id = acme.upload(api, "a.pdf", SIMPLE).json()["document_id"]
    path = f"/v1/documents/{document_id}/reprocess"
    assert api.post(path, headers=acme.headers).status_code == 409  # still waiting
    work()
    before = {chunk.id for chunk in chunks_of(acme, document_id)}
    assert api.post(path, headers=acme.headers).status_code == 202
    assert {chunk.id for chunk in chunks_of(acme, document_id)} == before  # searchable until the new ones are in
    work()
    after = {chunk.id for chunk in chunks_of(acme, document_id)}
    assert len(after) == len(before) and not after & before


def test_a_document_that_worked_stays_ready_when_processing_again_fails(api, acme, work, gemini, monkeypatch):
    document_id = acme.upload(api, "a.pdf", SIMPLE).json()["document_id"]
    work()
    gemini.error = ai.AIRefused("400")
    monkeypatch.setattr(worker, "EMBEDDING_MODEL", "a-newer-model")  # so that the old embeddings can't be reused
    api.post(f"/v1/documents/{document_id}/reprocess", headers=acme.headers)
    work()
    status = acme.status(api, document_id)
    assert (status["status"], status["error"]["code"]) == ("ready", "embedding_refused")
    assert len(chunks_of(acme, document_id)) == 1


def test_deleting_removes_the_file_the_chunks_and_the_record(api, acme, work):
    document_id = acme.upload(api, "a.pdf", SIMPLE).json()["document_id"]
    work()
    assert api.delete(f"/v1/documents/{document_id}", headers=acme.headers).status_code == 204
    assert chunks_of(acme, document_id) == []
    assert api.get(f"/v1/documents/{document_id}", headers=acme.headers).status_code == 404
    with pytest.raises(storage.FileMissing):
        storage.load(storage.key_for(acme.org_id, document_id))


def test_when_storage_is_down_nothing_is_half_deleted(api, acme, monkeypatch):
    document_id = acme.upload(api, "a.pdf", SIMPLE).json()["document_id"]

    def down(*_):
        raise storage.StorageUnavailable

    monkeypatch.setattr(storage, "delete", down)
    reply = api.delete(f"/v1/documents/{document_id}", headers=acme.headers)
    assert (reply.status_code, reply.json()["error"]["code"]) == (503, "storage_unavailable")
    assert api.get(f"/v1/documents/{document_id}", headers=acme.headers).status_code == 200


# --- The worker ---

def test_a_busy_gemini_is_retried_three_times(api, acme, work, gemini):
    document_id = acme.upload(api, "a.pdf", SIMPLE).json()["document_id"]
    gemini.error = ai.AIUnavailable()
    work()
    status = acme.status(api, document_id)
    assert (status["status"], status["attempts"], status["error"]["code"]) == ("queued", 1, "embedding_unavailable")
    assert not worker.run_one()  # it waits before trying again
    for _ in range(2):
        make_due()
        work()
    assert (acme.status(api, document_id)["status"], acme.status(api, document_id)["attempts"]) == ("failed", 3)

    gemini.error = None
    api.post(f"/v1/documents/{document_id}/reprocess", headers=acme.headers)
    work()
    assert acme.status(api, document_id)["error"] is None


def test_a_large_document_waits_for_gemini_and_carries_on(api, acme, gemini, monkeypatch):
    monkeypatch.setattr(ai, "BATCH", 1)
    content = files.pdf(*[part for n in range(4) for part in (files.text(f"Notice number {n}."), files.PageBreak())])
    document_id = acme.upload(api, "large.pdf", content).json()["document_id"]
    waits, busy, real = [], {1, 2, 4}, gemini.embed_documents
    calls = iter(range(100))

    def sometimes_busy(texts, title):
        if next(calls) in busy:
            raise ai.AIUnavailable("429 RESOURCE_EXHAUSTED")
        return real(texts, title)

    monkeypatch.setattr(ai, "embed_documents", sometimes_busy)
    assert worker.run_one(lambda seconds: waits.append(seconds))
    status = acme.status(api, document_id)
    assert (status["status"], status["attempts"], waits) == ("ready", 1, [60, 60, 60])
    assert len(gemini.texts) == len(chunks_of(acme, document_id)) == 4  # nothing was sent twice


def pages(count):
    return files.pdf(
        *[part for n in range(count) for part in (files.text(f"Notice number {n}."), files.PageBreak())]
    )


def saved(account):
    with owner.connect() as connection:
        return connection.scalar(
            select(func.count()).select_from(SavedEmbedding).where(SavedEmbedding.org_id == account.org_id)
        )


@pytest.fixture
def limited(gemini, monkeypatch):
    """Gemini accepts two batches of one text, then its limit is used up until a test sets left again."""
    monkeypatch.setattr(ai, "BATCH", 1)
    real, limit = gemini.embed_documents, {"left": 2}

    def embed_documents(texts, title):
        if not limit["left"]:
            raise ai.AIUnavailable("429 RESOURCE_EXHAUSTED")
        limit["left"] -= 1
        return real(texts, title)

    monkeypatch.setattr(ai, "embed_documents", embed_documents)
    return limit


def test_a_later_attempt_carries_on_from_the_last_batch(api, acme, zenith, work, gemini, limited):
    document_id = acme.upload(api, "large.pdf", pages(5)).json()["document_id"]
    work()
    assert (acme.status(api, document_id)["status"], saved(acme)) == ("queued", 2)
    assert chunks_of(acme, document_id) == []  # half a document can't be searched

    limited["left"] = 1
    for _ in range(2):  # the second and third attempts
        make_due()
        work()
    assert (acme.status(api, document_id)["status"], saved(acme), saved(zenith)) == ("failed", 3, 0)

    limited["left"] = 100
    api.post(f"/v1/documents/{document_id}/reprocess", headers=acme.headers)  # the Try again button
    work()
    found = chunks_of(acme, document_id)
    assert (acme.status(api, document_id)["status"], len(found), saved(acme)) == ("ready", 5, 0)
    assert len(gemini.texts) == 5  # nothing was sent twice
    for chunk in found:  # each passage has its own vector, not a neighbour's
        assert list(chunk.embedding) == pytest.approx(gemini.vector(chunk.content), abs=1e-4)


def test_embeddings_saved_for_another_model_are_not_used(api, acme, work, gemini, limited, monkeypatch):
    document_id = acme.upload(api, "large.pdf", pages(3)).json()["document_id"]
    work()
    assert saved(acme) == 2
    monkeypatch.setattr(worker, "EMBEDDING_MODEL", "a-newer-model")
    limited["left"] = 100
    make_due()
    work()
    assert (acme.status(api, document_id)["status"], len(gemini.texts), saved(acme)) == ("ready", 5, 0)


def test_unchanged_passages_are_not_sent_again(api, acme, zenith, work, gemini):
    first = acme.upload(api, "notices.pdf", pages(3)).json()["document_id"]
    work()
    api.post(f"/v1/documents/{first}/reprocess", headers=acme.headers)
    work()
    assert len(gemini.texts) == 3
    newer = acme.upload(api, "notices.pdf", pages(4)).json()["document_id"]
    work()
    assert gemini.texts[3:] == ["Notice number 3."]
    for chunk in chunks_of(acme, newer):  # each passage has its own vector, not a neighbour's
        assert list(chunk.embedding) == pytest.approx(gemini.vector(chunk.content), abs=1e-4)

    # Gemini is given the name too, and another organisation's work is never used.
    acme.upload(api, "other name.pdf", pages(5))
    zenith.upload(api, "notices.pdf", pages(3))
    work()
    assert len(gemini.texts) == 4 + 5 + 3


def test_deleting_a_half_finished_document_deletes_its_saved_embeddings(api, acme, work, limited):
    document_id = acme.upload(api, "large.pdf", pages(3)).json()["document_id"]
    work()
    assert saved(acme) == 2
    assert api.delete(f"/v1/documents/{document_id}", headers=acme.headers).status_code == 204
    assert saved(acme) == 0


def test_a_worker_that_lost_its_job_saves_nothing(api, acme, gemini):
    acme.upload(api, "a.pdf", SIMPLE)
    claim = worker.claim_next()
    with owner.begin() as connection:
        connection.execute(text("UPDATE ingestion_jobs SET attempts = attempts + 1"))
    with pytest.raises(worker.ClaimLost):
        worker.save_embeddings(claim, {"x": gemini.vector("x")}, Decimal(0))
    assert saved(acme) == 0


def test_a_gemini_that_stays_busy_ends_the_attempt(api, acme, gemini):
    document_id = acme.upload(api, "a.pdf", SIMPLE).json()["document_id"]
    gemini.error, waits = ai.AIUnavailable("429 RESOURCE_EXHAUSTED"), []
    assert worker.run_one(lambda seconds: waits.append(seconds))
    assert (acme.status(api, document_id)["status"], len(waits)) == ("queued", worker.MAX_WAITS)


def test_an_unexpected_error_is_not_shown_to_the_user(api, acme, work, monkeypatch):
    document_id = acme.upload(api, "a.pdf", SIMPLE).json()["document_id"]
    monkeypatch.setattr(worker, "make_chunks", lambda blocks: 1 / 0)
    work()
    assert acme.status(api, document_id)["error"]["code"] == "internal_error"


def test_a_job_whose_worker_died_is_picked_up_again(api, acme, work):
    document_id = acme.upload(api, "a.pdf", SIMPLE).json()["document_id"]
    dead = worker.claim_next()
    worker.rescue_stale_jobs()
    assert not worker.run_one()  # still within its time

    with owner.begin() as connection:
        connection.execute(text("UPDATE ingestion_jobs SET locked_at = now() - interval '11 minutes'"))
    worker.rescue_stale_jobs()
    make_due()
    work()
    assert acme.status(api, document_id)["status"] == "ready"

    before = [chunk.id for chunk in chunks_of(acme, document_id)]
    with pytest.raises(worker.ClaimLost):
        worker.process(dead, lambda seconds: True)  # the first worker wakes up late and must not touch anything
    assert [chunk.id for chunk in chunks_of(acme, document_id)] == before


def test_a_document_deleted_while_it_is_processed_leaves_nothing(api, acme, gemini, monkeypatch):
    document_id = acme.upload(api, "a.pdf", SIMPLE).json()["document_id"]
    real = gemini.embed_documents

    def delete_meanwhile(texts, title):
        assert api.delete(f"/v1/documents/{document_id}", headers=acme.headers).status_code == 204
        return real(texts, title)

    monkeypatch.setattr(ai, "embed_documents", delete_meanwhile)
    assert worker.run_one()
    assert chunks_of(acme, document_id) == []


def test_many_workers_never_take_the_same_job(api, acme, gemini):
    for n in range(8):
        content = files.pdf(files.text(f"Notice number {n}."))
        assert acme.upload(api, f"{n}.pdf", content).status_code == 202
    claims, ready = [], threading.Barrier(4)

    def take():
        ready.wait()
        while claim := worker.claim_next():
            claims.append(claim.job_id)

    threads = [threading.Thread(target=take) for _ in range(4)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert len(claims) == len(set(claims)) == 8


def test_the_worker_stops_between_jobs_when_asked(api, acme, gemini):
    for n in range(2):
        acme.upload(api, f"{n}.pdf", files.pdf(files.text(f"Notice number {n}.")))
    answers = iter([False, True])
    worker.run(lambda seconds: next(answers))
    with organisation_session(acme.org_id) as db:
        states = db.scalars(select(IngestionJob.status).order_by(IngestionJob.created_at)).all()
    assert states == ["succeeded", "queued"]
