"""Follow-up questions, earlier conversations and feedback."""
from uuid import uuid4

import pytest
from sqlalchemy import text

from app import ai
from app.auth import Member
from app.chat import Answer
from app.follow_ups import FollowUp
from app.models import Conversation, Feedback, Message, QueryRun
from tests import files
from tests.conftest import owner
from tests.test_chat import events_of, rows

LEASE = files.pdf(files.text("The rent for the office is due on the fifth."))


@pytest.fixture
def first(api, acme, work):
    """An answered question to ask on from."""
    acme.lease = acme.upload(api, "Lease.pdf", LEASE).json()["document_id"]
    work()
    return acme.ask(api, "Tell me about the office rent.").json()


@pytest.fixture
def colleague(api, acme, zenith):
    """Somebody else in the same organisation."""
    with owner.begin() as connection:
        connection.execute(text("DELETE FROM memberships WHERE user_id = :user"), {"user": zenith.user_id})
        connection.execute(text("INSERT INTO memberships (org_id, user_id, role) VALUES (:org, :user, 'admin')"), {
            "org": acme.org_id, "user": zenith.user_id,
        })
    tokens = api.post("/v1/auth/login", json={"email": zenith.email, "password": "correct horse battery"}).json()
    return {"Authorization": f"Bearer {tokens['access_token']}"}


# --- Follow-up questions ---

def test_a_follow_up_is_written_out_before_the_search(api, acme, first, gemini):
    reply = acme.ask(api, "When is it due?", conversation_id=first["conversation_id"]).json()
    assert reply["conversation_id"] == first["conversation_id"] and first["understood_as"] is None
    assert reply["understood_as"] == gemini.full_question
    [asked_from] = gemini.conversations
    assert "Person: Tell me about the office rent." in asked_from
    assert "Assistant: The answer is in the first source ." in asked_from  # without its source numbers
    assert asked_from.endswith("<next_question>When is it due?</next_question>")
    # The answer is written from the full question alone, without the conversation.
    assert gemini.full_question in gemini.prompts[-1] and "Tell me about" not in gemini.prompts[-1]
    messages = rows(acme, Message, Message.created_at)
    assert [message.content for message in messages if message.role == "user"] == [
        "Tell me about the office rent.", "When is it due?",
    ]
    run = rows(acme, QueryRun, QueryRun.created_at)[-1]
    assert (run.query_text, run.config["understood_as"]) == ("When is it due?", gemini.full_question)


def test_a_question_that_needs_no_change_says_so_and_its_cost_counts(api, acme, first, gemini, monkeypatch):
    write_json = gemini.write_json

    def counted(prompt, schema, system, usage, patient):
        usage.input_tokens = 100
        return write_json(prompt, schema)

    monkeypatch.setattr(ai, "write_json", counted)
    gemini.full_question = "How many plants are there?"
    acme.ask(api, "How many plants are there?", conversation_id=first["conversation_id"])
    run = rows(acme, QueryRun, QueryRun.created_at)[-1]
    assert run.config["understood_as"] is None
    before = rows(acme, QueryRun, QueryRun.created_at)[0]
    assert run.input_tokens == before.input_tokens + 200  # writing it out and checking the answer


@pytest.mark.parametrize("full_question", [None, "  "])
def test_without_a_full_question_the_one_before_helps(api, acme, first, gemini, monkeypatch, full_question):
    gemini.full_question = full_question
    reply = acme.ask(api, "When is it due?", conversation_id=first["conversation_id"]).json()
    assert reply["understood_as"] == "Tell me about the office rent. When is it due?"
    assert reply["status"] == "answered"


def test_after_only_a_failed_question_there_is_nothing_to_look_back_on(api, acme, first, gemini):
    with owner.begin() as connection:
        connection.execute(text("UPDATE messages SET content = '', answer_status = 'failed'"))
    reply = acme.ask(api, "When is the rent due?", conversation_id=first["conversation_id"]).json()
    assert reply["understood_as"] is None and gemini.conversations == []


def test_the_page_is_told_how_a_follow_up_was_understood(api, acme, first, gemini):
    events = events_of(acme.ask(api, "When is it due?", conversation_id=first["conversation_id"], stream=True))
    assert events[0][0] == "start" and events[0][1]["understood_as"] == gemini.full_question


def test_a_conversation_deleted_during_the_answer_stays_deleted(api, acme, first):
    follow_up = FollowUp(first["conversation_id"], "When?", "When is the rent due?", ai.Usage())
    answer = Answer(Member(acme.org_id, acme.user_id, "admin"), "When is the rent due?", [], 0, 0, follow_up=follow_up)
    api.delete(f"/v1/conversations/{first['conversation_id']}", headers=acme.headers)
    assert [name for name, _ in answer.events()][-1] == "done"
    assert rows(acme, Conversation) == rows(acme, Message) == rows(acme, QueryRun) == []


# --- Earlier conversations ---

def test_a_conversation_can_be_read_again(api, acme, first):
    acme.ask(api, "When is it due?", conversation_id=first["conversation_id"])
    address = f"/v1/conversations/{first['conversation_id']}"
    found = api.get(address, headers=acme.headers).json()
    assert found["title"] == "Tell me about the office rent."
    question, answer, _, second = found["messages"]
    assert (question["role"], question["status"], question["citations"]) == ("user", None, [])
    assert (answer["id"], answer["content"], answer["status"]) == (first["message_id"], first["answer"], "answered")
    assert answer["citations"] == first["citations"] and answer["groundedness"] == 1.0
    assert (answer["understood_as"], second["understood_as"]) == (None, "When is the rent for the office due?")

    api.delete(f"/v1/documents/{acme.lease}", headers=acme.headers)
    [citation] = api.get(address, headers=acme.headers).json()["messages"][1]["citations"]
    assert (citation["document_name"], citation["document_id"], citation["passage"]) == ("Lease.pdf", None, None)


def test_conversations_are_listed_with_the_last_used_first(api, acme, first):
    second = acme.ask(api, "Another matter?").json()
    acme.ask(api, "When is it due?", conversation_id=first["conversation_id"])
    page = api.get("/v1/conversations?limit=1", headers=acme.headers).json()
    assert [item["id"] for item in page["items"]] == [first["conversation_id"]]
    rest = api.get(f"/v1/conversations?limit=1&cursor={page['next_cursor']}", headers=acme.headers).json()
    assert [item["id"] for item in rest["items"]] == [second["conversation_id"]] and rest["next_cursor"] is None


def test_deleting_a_conversation_deletes_all_of_it(api, acme, first):
    api.post("/v1/feedback", json={"message_id": first["message_id"], "rating": 1}, headers=acme.headers)
    address = f"/v1/conversations/{first['conversation_id']}"
    assert api.delete(address, headers=acme.headers).status_code == 204
    assert api.get(address, headers=acme.headers).status_code == 404
    assert rows(acme, Message) == rows(acme, QueryRun) == rows(acme, Feedback) == []


def test_nobody_else_can_use_your_conversation_not_even_a_colleague(api, acme, first, colleague, gemini):
    conversation, address = first["conversation_id"], f"/v1/conversations/{first['conversation_id']}"
    assert api.get("/v1/conversations", headers=colleague).json()["items"] == []
    replies = [
        api.get(address, headers=colleague), api.delete(address, headers=colleague),
        api.post("/v1/chat", json={"question": "And?", "conversation_id": conversation}, headers=colleague),
        api.post("/v1/feedback", json={"message_id": first["message_id"], "rating": 1}, headers=colleague),
    ]
    assert [reply.status_code for reply in replies] == [404] * 4 and gemini.conversations == []
    assert api.get(address, headers=acme.headers).status_code == 200


# --- Feedback ---

def test_an_answer_can_be_rated_and_rated_again(api, acme, first):
    def rate(**said):
        return api.post("/v1/feedback", json={"message_id": first["message_id"], **said}, headers=acme.headers)

    assert rate(rating=1).json() == {"message_id": first["message_id"], "rating": 1, "comment": None}
    assert rate(rating=-1, comment=" It's the sixth. ").json()["comment"] == "It's the sixth."
    [feedback] = rows(acme, Feedback)
    assert (feedback.rating, feedback.comment) == (-1, "It's the sixth.")
    found = api.get(f"/v1/conversations/{first['conversation_id']}", headers=acme.headers).json()
    assert [message["rating"] for message in found["messages"]] == [None, -1]
    assert rate(rating=0).status_code == rate(rating=1, comment="x" * 2001).status_code == 422


def test_only_an_answer_can_be_rated(api, acme, first):
    question = rows(acme, Message, Message.created_at)[0]
    for message_id in (str(question.id), str(uuid4())):
        reply = api.post("/v1/feedback", json={"message_id": message_id, "rating": 1}, headers=acme.headers)
        assert reply.status_code == 404
