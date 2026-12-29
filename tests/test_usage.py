"""The admin's report on cost, speed, refusals and ratings."""
from datetime import timedelta

from sqlalchemy import text

from app import ai, security
from tests import files
from tests.conftest import owner

LEASE = files.VARIED["simple.pdf"][0]


def usage(api, account, query=""):
    reply = api.get(f"/v1/usage{query}", headers=account.headers)
    assert reply.status_code == 200, reply.text
    return reply.json()


def run(statement, **values):
    with owner.begin() as connection:
        connection.execute(text(statement), values)


def test_with_no_questions_there_is_nothing_to_report(api, acme):
    report = usage(api, acme)
    assert (report["questions"], report["days"], float(report["cost_usd"])) == (0, [], 0)
    assert report["answer_seconds"] == report["checked_seconds"] == {"median": None, "p95": None}


def test_it_counts_how_questions_ended_and_what_they_cost(api, acme, zenith, gemini, work):
    for account in (acme, zenith):
        account.upload(api, "Lease.pdf", LEASE)
    work()
    answered = acme.ask(api, "When is the rent due?").json()
    gemini.unsupported = ["It is due on the ninth."]
    warned = acme.ask(api, "And the deposit?").json()
    gemini.reply = ["NO_ANSWER"]
    assert acme.ask(api, "Who won?").json()["status"] == "insufficient_evidence"
    gemini.reply, gemini.error_while_writing = ["The"], ai.AIUnavailable("busy")
    assert acme.ask(api, "And now?").status_code == 503
    gemini.error_while_writing = None
    api.post("/v1/search", json={"query": "rent"}, headers=acme.headers)  # not a question, so it isn't counted
    for message, rating in ((answered, 1), (warned, -1)):
        api.post("/v1/feedback", json={"message_id": message["message_id"], "rating": rating}, headers=acme.headers)

    report = usage(api, acme)
    ended = {"questions": 4, "answered": 2, "refused": 1, "failed": 1}
    assert report.items() >= {**ended, "warned": 1, "unchecked": 0, "helpful": 1, "unhelpful": 1}.items()
    [today] = report["days"]
    assert today.items() >= {**ended, "day": str(security.now().date())}.items()
    assert 0 < float(today["cost_usd"]) == float(report["cost_usd"]) == float(report["spent_today_usd"])
    assert float(report["daily_limit_usd"]) == 1
    assert usage(api, zenith)["questions"] == 0

    # What was spent stays, also when the question doesn't.
    api.delete(f"/v1/conversations/{answered['conversation_id']}", headers=acme.headers)
    after = usage(api, acme)
    assert (after["questions"], after["helpful"], after["cost_usd"]) == (3, 0, report["cost_usd"])


def test_the_time_of_the_check_is_kept_apart(api, acme, gemini, work):
    acme.upload(api, "Lease.pdf", LEASE)
    work()
    for _ in range(4):
        acme.ask(api, "When is the rent due?")
    run("UPDATE query_runs SET total_ms = 3000, check_ms = 1000")
    run("UPDATE query_runs SET total_ms = 9000, check_ms = NULL WHERE id = (SELECT id FROM query_runs LIMIT 1)")
    report = usage(api, acme)
    assert report["answer_seconds"] == {"median": 2, "p95": 9}
    assert report["checked_seconds"] == {"median": 3, "p95": 9}
    # Whoever waits for the check only sees the answer after it.
    run("UPDATE query_runs SET total_ms = 3000, check_ms = 1000, config = config || '{\"wait_for_check\": true}'")
    assert usage(api, acme)["answer_seconds"] == {"median": 3, "p95": 3}


def test_only_the_chosen_days_count(api, acme, gemini):
    acme.ask(api, "When is the rent due?")
    acme.ask(api, "And the deposit?")
    ago = security.now() - timedelta(days=7)
    run("UPDATE query_runs SET created_at = :ago WHERE query_text = 'And the deposit?'", ago=ago)
    run("INSERT INTO spending VALUES (:org, :day, 0.5)", org=acme.org_id, day=ago.date())
    week, longer = usage(api, acme, "?days=7"), usage(api, acme, "?days=8")
    assert (week["questions"], float(week["cost_usd"])) == (1, 0)
    assert (longer["questions"], float(longer["cost_usd"]), float(longer["spent_today_usd"])) == (2, 0.5, 0)
    assert [day["day"] for day in longer["days"]] == [str(security.now().date()), str(ago.date())]
    assert api.get("/v1/usage?days=0", headers=acme.headers).status_code == 422


def test_it_never_holds_what_people_asked(api, acme, gemini):
    colleague = acme.add_colleague(api)
    api.post("/v1/chat", json={"question": "Am I being let go?", "stream": False}, headers=colleague.headers)
    reply = api.get("/v1/usage", headers=acme.headers)
    assert reply.json()["questions"] == 1 and "let go" not in reply.text
