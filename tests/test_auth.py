from datetime import timedelta
from uuid import uuid4

import jwt
import pytest
from sqlalchemy import text, update

from app import security
from app.db import SessionLocal
from app.models import RefreshToken
from tests.conftest import PASSWORD, owner


def login(api, email, password=PASSWORD):
    return api.post("/v1/auth/login", json={"email": email, "password": password})


def refresh(api, token):
    return api.post("/v1/auth/refresh", json={"refresh_token": token})


def test_sign_up_then_sign_in(api, acme):
    reply = login(api, " Admin@Acme.example ")
    assert reply.status_code == 200
    headers = {"Authorization": f"Bearer {reply.json()['access_token']}"}
    assert api.get("/v1/documents", headers=headers).status_code == 200


def test_whoever_signs_up_is_the_admin(acme):
    with owner.connect() as connection:
        assert connection.execute(text("SELECT role FROM memberships")).scalars().all() == ["admin"]


def test_an_email_can_only_be_used_once(api, acme):
    body = {"organisation_name": "Copy", "email": acme.email.upper(), "password": PASSWORD}
    reply = api.post("/v1/auth/register", json=body)
    assert (reply.status_code, reply.json()["error"]["code"]) == (409, "email_taken")
    with owner.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM organisations")) == 1


@pytest.mark.parametrize("change", [
    {"email": "nonsense"}, {"password": "short"}, {"organisation_name": "  "}, {"organisation_name": "a\0b"},
])
def test_bad_sign_ups_are_refused(api, change):
    body = {"organisation_name": "Acme", "email": "a@b.example", "password": PASSWORD} | change
    reply = api.post("/v1/auth/register", json=body)
    assert reply.status_code == 422
    assert next(iter(change)) in reply.json()["error"]["message"]


def test_wrong_email_and_wrong_password_look_the_same(api, acme):
    wrong_password, wrong_email = login(api, acme.email, "wrong"), login(api, "nobody@acme.example")
    assert wrong_password.status_code == wrong_email.status_code == 401
    assert wrong_password.json()["error"]["message"] == wrong_email.json()["error"]["message"]


def forged(acme, secret="another-secret-" * 4, algorithm="HS256", **change):
    claims = {"sub": acme.user_id, "org": acme.org_id, "exp": security.now() + timedelta(hours=1), "iat": security.now()} | change
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, secret, algorithm)


def test_bad_access_tokens_are_refused(api, acme):
    ours = security.jwt_secret()
    bad = {
        "nonsense": "nonsense",
        "someone else's signature": forged(acme),
        "no signature": forged(acme, secret="", algorithm="none"),
        "expired": forged(acme, ours, exp=security.now() - timedelta(seconds=1)),
        "never expires": forged(acme, ours, exp=None),
        "an organisation they aren't in": forged(acme, ours, org=str(uuid4())),
    }
    for reason, token in bad.items():
        reply = api.get("/v1/documents", headers={"Authorization": f"Bearer {token}"})
        assert reply.status_code == 401, reason
    assert api.get("/v1/documents").status_code == 401
    assert api.get("/v1/documents", headers={"Authorization": f"Bearer {forged(acme, ours)}"}).status_code == 200


def test_a_removed_member_is_out_at_once(api, acme):
    with owner.begin() as connection:
        connection.execute(text("DELETE FROM memberships"))
    assert api.get("/v1/documents", headers=acme.headers).status_code == 401
    assert refresh(api, acme.tokens["refresh_token"]).status_code == 401


def test_a_refresh_token_works_once_and_reuse_ends_every_session(api, acme):
    first = acme.tokens["refresh_token"]
    second = refresh(api, first).json()["refresh_token"]
    assert refresh(api, first).status_code == 401
    assert refresh(api, second).status_code == 401


def test_an_expired_refresh_token_is_refused(api, acme):
    with SessionLocal() as db:
        db.execute(update(RefreshToken).values(expires_at=security.now()))
        db.commit()
    assert refresh(api, acme.tokens["refresh_token"]).status_code == 401


def test_signing_out_ends_only_your_own_session(api, acme, zenith):
    theirs, ours = zenith.tokens["refresh_token"], acme.tokens["refresh_token"]
    for token in (theirs, ours):
        assert api.post("/v1/auth/logout", json={"refresh_token": token}, headers=acme.headers).status_code == 204
    assert refresh(api, theirs).status_code == 200
    assert refresh(api, ours).status_code == 401


def test_tokens_and_passwords_are_not_stored_as_they_are(acme):
    with owner.connect() as connection:
        saved = str(connection.execute(text("SELECT * FROM refresh_tokens, users")).all())
    assert acme.tokens["refresh_token"] not in saved and PASSWORD not in saved
