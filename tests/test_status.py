"""The Status page, and the address an alarm asks."""
from datetime import timedelta

import pytest
from sqlalchemy import text

from app import ai, health, status, storage, worker
from app.db import SessionLocal
from app.security import now
from tests import files
from tests.conftest import owner

LEASE = files.VARIED["simple.pdf"][0]


@pytest.fixture
def running(api, gemini):
    """A worker that has just reported."""
    worker.report()


def run(statement, **values):
    with owner.begin() as connection:
        return connection.execute(text(statement), values)


def look_again():
    status.last_look = None
    health.write_counts(SessionLocal)
    return {part.name: part for part in status.look().parts}


def broken():
    return {name for name, part in look_again().items() if part.status == "problem"}


def fail(part, times=3, problem="busy"):
    for _ in range(times):
        health.went_wrong(part, problem)


def test_when_everything_works_anyone_can_see_that_and_nothing_else(api, running):
    reply = api.get("/statusz")
    assert (reply.status_code, reply.json()) == (200, {"status": "ok"})


def test_the_alarm_names_the_broken_part_without_details(api, running, gemini):
    gemini.error = ai.AIUnavailable("503 UNAVAILABLE")
    reply = api.get("/statusz")
    assert reply.status_code == 503
    assert reply.json()["error"]["message"] == "Not working: Gemini for searching and uploads, Gemini for answers"


def test_a_real_look_happens_at_most_once_a_minute(api, running, gemini, monkeypatch):
    assert api.get("/statusz").status_code == 200
    gemini.error = ai.AIUnavailable("busy")
    assert api.get("/statusz").status_code == 200
    later = now() + timedelta(seconds=status.LOOK_SECONDS + 1)
    monkeypatch.setattr(status, "now", lambda: later)
    assert api.get("/statusz").status_code == 503


def test_storage_that_refuses_is_noticed_at_once(running, monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "not-there")
    assert broken() == {"File storage"}


def test_the_look_itself_is_not_counted_as_use(running):
    assert look_again()["File storage"].failed_share is None


def test_a_few_failures_are_bad_luck_and_a_success_ends_the_problem(running):
    fail("gemini_answers", times=2)
    assert broken() == set()
    fail("gemini_answers", times=1, problem="Today's limit is used up")
    assert look_again()["Gemini for answers"].detail == "Today's limit is used up"
    health.went_well("gemini_answers")
    found = look_again()["Gemini for answers"]
    assert (found.status, found.failed_share) == ("ok", 0.75)


def test_old_failures_stop_counting(running, monkeypatch):
    monkeypatch.setattr(health, "now", lambda: now() - timedelta(hours=5))
    fail("uploads")
    assert broken() == set()
    assert look_again()["Reading uploads"].failed_share == 1.0  # still in the last 24 hours


def test_counts_from_several_places_add_up_and_old_ones_go(running, monkeypatch):
    fail("storage", times=1)
    health.write_counts(SessionLocal)
    health.went_well("storage")
    health.write_counts(worker.open_session)
    assert run("SELECT ok, failed, last_problem FROM service_counts").all() == [(1, 1, "busy")]
    run("UPDATE service_counts SET hour = hour - interval '8 days'")
    health.went_well("storage")
    health.write_counts(SessionLocal)
    assert run("SELECT ok, failed FROM service_counts").all() == [(1, 0)]


def test_a_database_that_is_down_does_not_stop_the_counting(monkeypatch):
    health.went_well("storage")

    def down():
        raise OSError("no database")

    health.write_counts(down)  # says so in the log, and goes on
    assert health.tallies == {}


def test_a_silent_worker_is_noticed(api, gemini):
    assert broken() == {"Worker"}  # it never started
    worker.report()
    assert broken() == set()
    run("UPDATE worker_status SET seen_at = now() - interval '11 minutes'")
    assert look_again()["Worker"].detail == "No sign of life for 11 minutes"


def test_a_queue_that_does_not_move_is_noticed(api, acme, gemini):
    acme.upload(api, "Lease.pdf", LEASE)
    worker.report()
    assert broken() == set()
    run("UPDATE ingestion_jobs SET run_after = now() - interval '40 minutes'")
    worker.report()  # too soon after the last one
    assert broken() == set()
    worker.last_report = float("-inf")
    worker.report()
    assert look_again()["Queue"].detail == "An upload has waited for 40 minutes"


def test_only_failures_that_are_not_the_files_count_against_the_service(api, acme, running, work, gemini, monkeypatch):
    for number in range(3):
        acme.upload(api, f"broken{number}.pdf", b"%PDF-1.4 broken" + bytes([number]))
    work()
    assert "Reading uploads" not in broken()

    def crash(*args):
        raise RuntimeError("LEASE of Mr Kamau")

    monkeypatch.setattr(worker, "extract", crash)
    for number in range(3):
        acme.upload(api, f"fine{number}.pdf", LEASE + bytes([number]))
    work()
    found = look_again()["Reading uploads"]
    assert (found.status, found.detail) == ("problem", "Something went wrong on our side while reading this file.")


def test_storage_calls_are_counted(api, acme, running, work):
    acme.upload(api, "Lease.pdf", LEASE)
    work()
    with pytest.raises(storage.FileMissing):
        storage.load("nothing")
    health.write_counts(SessionLocal)
    assert run("SELECT ok, failed FROM service_counts WHERE part = 'storage'").all() == [(3, 0)]


def test_an_admin_sees_their_own_uploads_and_why_they_failed(api, acme, zenith, running, work):
    acme.upload(api, "Lease.pdf", LEASE)
    acme.upload(api, "Broken.pdf", b"%PDF-1.4 broken")
    work()
    acme.upload(api, "Waiting.pdf", LEASE + b" ")
    reply = api.get("/v1/status", headers=acme.headers).json()
    assert reply["queue"]["waiting"] == 1 and reply["queue"]["waiting_since"]
    assert (reply["uploads"]["ready"], reply["uploads"]["failed"]) == (1, 1)
    assert [(each["code"], each["ours"], each["count"]) for each in reply["uploads"]["failures"]] == [
        ("damaged_file", False, 1),
    ]

    theirs = api.get("/v1/status", headers=zenith.headers).json()
    assert theirs["queue"] == {"waiting": 0, "running": 0, "waiting_since": None}
    assert theirs["uploads"] == {"ready": 0, "failed": 0, "failures": []}
