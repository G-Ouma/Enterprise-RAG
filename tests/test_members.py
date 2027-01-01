"""Who may do what, and how people join and leave an organisation."""
from datetime import timedelta
from threading import Barrier, Thread
from uuid import uuid4

import pytest
from sqlalchemy import text, update

from app import security
from app.db import SessionLocal
from app.main import app
from app.models import Invitation
from tests.conftest import PASSWORD, owner

# The least a person needs to be for each endpoint. None: no sign-in at all.
LEAST_ROLE = {
    "GET /healthz": None,
    "GET /readyz": None,
    "GET /statusz": None,
    "POST /v1/auth/register": None,
    "POST /v1/auth/login": None,
    "POST /v1/auth/refresh": None,
    "POST /v1/auth/accept-invitation": None,
    "POST /v1/auth/request-password-reset": None,
    "POST /v1/auth/reset-password": None,
    "POST /v1/auth/request-confirmation": "viewer",
    "POST /v1/auth/confirm-email": "viewer",
    "POST /v1/auth/logout": "viewer",
    "GET /v1/members": "admin",
    "POST /v1/members": "admin",
    "PATCH /v1/members/{user_id}": "admin",
    "DELETE /v1/members/{user_id}": "admin",
    "GET /v1/documents": "viewer",
    "GET /v1/documents/{document_id}": "viewer",
    "GET /v1/documents/{document_id}/status": "viewer",
    "GET /v1/documents/{document_id}/file": "viewer",
    "POST /v1/documents/upload": "editor",
    "POST /v1/documents/{document_id}/reprocess": "editor",
    "DELETE /v1/documents/{document_id}": "editor",
    "POST /v1/search": "viewer",
    "POST /v1/chat": "viewer",
    "GET /v1/conversations": "viewer",
    "GET /v1/conversations/{conversation_id}": "viewer",
    "DELETE /v1/conversations/{conversation_id}": "viewer",
    "POST /v1/feedback": "viewer",
    "GET /v1/usage": "admin",
    "GET /v1/status": "admin",
}
ROLES = ["viewer", "editor", "admin"]


def test_every_endpoint_has_a_role():
    """Fails when an endpoint is added and nobody has decided who may use it."""
    paths = app.openapi()["paths"].items()
    assert {f"{method.upper()} {path}" for path, methods in paths for method in methods} == set(LEAST_ROLE)


@pytest.mark.parametrize("endpoint", [name for name, role in LEAST_ROLE.items() if role])
def test_only_people_with_the_role_get_in(api, acme, gemini, endpoint):
    method, path = endpoint.split()
    path = path.replace("{", "").replace("}", "")  # not an ID, so nobody gets further than the check of the request

    assert api.request(method, path).status_code == 401
    for role in ROLES:
        acme.set_role(role)
        status = api.request(method, path, headers=acme.headers).status_code
        if ROLES.index(role) < ROLES.index(LEAST_ROLE[endpoint]):
            assert status == 403, role
        else:
            assert status in (200, 202, 422), role


# --- Joining ---

def members(api, account, query=""):
    reply = api.get(f"/v1/members{query}", headers=account.headers)
    assert reply.status_code == 200
    return reply.json()


def invite(api, account, email="new@staff.example", role="viewer"):
    return api.post("/v1/members", json={"email": email, "role": role}, headers=account.headers)


def accept(api, token, email="new@staff.example", password=PASSWORD):
    return api.post("/v1/auth/accept-invitation", json={"token": token, "email": email, "password": password})


def sign_in(api, email, password=PASSWORD):
    return api.post("/v1/auth/login", json={"email": email, "password": password})


def test_an_invited_person_joins_with_their_role(api, acme):
    invited = invite(api, acme, " New@Staff.example ", "editor").json()
    assert (invited["email"], invited["role"], invited["joined"]) == ("new@staff.example", "editor", False)
    assert sign_in(api, "new@staff.example").status_code == 401  # there's no password yet

    joined = accept(api, invited["invitation_token"])
    assert (joined.status_code, joined.json()["role"]) == (200, "editor")
    headers = {"Authorization": f"Bearer {joined.json()['access_token']}"}
    [document] = api.get("/v1/documents", headers=headers).json()["items"]
    assert document["id"] == acme.document_id

    assert sign_in(api, "new@staff.example").json()["role"] == "editor"
    assert [(item["email"], item["role"], item["joined"]) for item in members(api, acme)["items"]] == [
        ("new@staff.example", "editor", True), (acme.email, "admin", True),
    ]


def test_an_invitation_works_once_and_only_for_its_email(api, acme):
    token = invite(api, acme).json()["invitation_token"]
    assert accept(api, token, "other@staff.example").json()["error"]["code"] == "wrong_email"
    assert accept(api, token, password="short").status_code == 422
    assert accept(api, token).status_code == 200
    again = accept(api, token, password="a different password")
    assert (again.status_code, again.json()["error"]["code"]) == (400, "invalid_invitation")
    assert accept(api, "made-up").status_code == 400
    assert sign_in(api, "new@staff.example").status_code == 200


def test_an_old_invitation_no_longer_works(api, acme):
    token = invite(api, acme).json()["invitation_token"]
    with SessionLocal() as db:
        db.execute(update(Invitation).values(expires_at=security.now() - timedelta(seconds=1)))
        db.commit()
    assert accept(api, token).status_code == 400


def test_inviting_again_replaces_the_link_and_the_role(api, acme):
    first = invite(api, acme).json()
    second = invite(api, acme, role="admin").json()
    assert first["user_id"] == second["user_id"]
    assert accept(api, first["invitation_token"]).status_code == 400
    assert accept(api, second["invitation_token"]).json()["role"] == "admin"


def test_people_with_an_account_cannot_be_invited(api, acme, zenith):
    assert invite(api, acme, acme.email).json()["error"]["code"] == "already_a_member"
    assert invite(api, acme, zenith.email).json()["error"]["code"] == "email_taken"
    invite(api, zenith, "wanted@staff.example")
    assert invite(api, acme, "wanted@staff.example").json()["error"]["code"] == "email_taken"
    assert invite(api, acme, role="owner").status_code == 422


def test_the_link_is_not_stored_as_it_is(api, acme):
    token = invite(api, acme).json()["invitation_token"]
    with owner.connect() as connection:
        assert token not in str(connection.execute(text("SELECT * FROM invitations")).all())


def test_members_come_a_page_at_a_time(api, acme):
    for number in range(3):
        invite(api, acme, f"{number}@staff.example")
    first = members(api, acme, "?limit=2")
    second = members(api, acme, f"?limit=2&cursor={first['next_cursor']}")
    assert [item["email"] for item in first["items"] + second["items"]] == [
        "2@staff.example", "1@staff.example", "0@staff.example", acme.email,
    ]
    assert second["next_cursor"] is None


# --- Changing and leaving ---

def change(api, account, user_id, role):
    return api.patch(f"/v1/members/{user_id}", json={"role": role}, headers=account.headers)


def remove(api, account, user_id):
    return api.delete(f"/v1/members/{user_id}", headers=account.headers)


def test_a_new_role_counts_at_once(api, acme):
    colleague = acme.add_colleague(api, "viewer")
    delete = lambda: api.delete(f"/v1/documents/{uuid4()}", headers=colleague.headers).status_code  # noqa: E731
    assert delete() == 403
    assert change(api, acme, colleague.user_id, "editor").json()["role"] == "editor"
    assert delete() == 404
    refreshed = api.post("/v1/auth/refresh", json={"refresh_token": colleague.tokens["refresh_token"]})
    assert refreshed.json()["role"] == "editor"


def test_a_removed_member_loses_access_but_their_documents_stay(api, acme, gemini, work):
    colleague = acme.add_colleague(api, "editor")
    file = {"file": ("Note.pdf", b"%PDF-1.4 damaged")}
    uploaded = api.post("/v1/documents/upload", files=file, headers=colleague.headers).json()["document_id"]
    api.post("/v1/chat", json={"question": "Anything?", "stream": False}, headers=colleague.headers)

    assert remove(api, acme, colleague.user_id).status_code == 204
    assert api.get("/v1/documents", headers=colleague.headers).status_code == 401
    assert sign_in(api, colleague.email).status_code == 401
    refreshed = api.post("/v1/auth/refresh", json={"refresh_token": colleague.tokens["refresh_token"]})
    assert refreshed.status_code == 401
    assert api.get(f"/v1/documents/{uploaded}", headers=acme.headers).status_code == 200
    with owner.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM conversations")) == 0
    assert acme.add_colleague(api, "viewer").user_id != colleague.user_id  # they can come back, starting afresh


def test_an_unused_invitation_can_be_withdrawn(api, acme):
    invited = invite(api, acme).json()
    assert remove(api, acme, invited["user_id"]).status_code == 204
    assert accept(api, invited["invitation_token"]).status_code == 400


def test_there_is_always_an_admin(api, acme):
    invite(api, acme, role="admin")  # can't manage anything until they join
    for reply in (change(api, acme, acme.user_id, "viewer"), remove(api, acme, acme.user_id)):
        assert (reply.status_code, reply.json()["error"]["code"]) == (409, "last_admin")
    assert change(api, acme, acme.user_id, "admin").status_code == 200

    acme.add_colleague(api, "admin")
    assert remove(api, acme, acme.user_id).status_code == 204


def test_two_admins_cannot_remove_each_other_at_the_same_moment(api, acme):
    colleague = acme.add_colleague(api, "admin")
    ready, replies = Barrier(2), []

    def remove_the_other(account, user_id):
        ready.wait()
        replies.append(remove(api, account, user_id).status_code)

    threads = [Thread(target=remove_the_other, args=pair) for pair in ((acme, colleague.user_id), (colleague, acme.user_id))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert replies.count(204) == 1 and set(replies) <= {204, 401, 409}
    with owner.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM memberships WHERE role = 'admin'")) == 1


def test_another_organisations_members_are_out_of_reach(api, acme, zenith):
    colleague = zenith.add_colleague(api)
    for reply in (
        change(api, acme, colleague.user_id, "admin"), remove(api, acme, colleague.user_id),
        change(api, acme, zenith.user_id, "viewer"), remove(api, acme, uuid4()),
    ):
        assert (reply.status_code, reply.json()["error"]["code"]) == (404, "not_found")
    assert [item["email"] for item in members(api, acme)["items"]] == [acme.email]
    assert len(members(api, zenith)["items"]) == 2
