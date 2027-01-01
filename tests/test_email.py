"""Choosing a new password and confirming an address, with codes sent by email. A stand-in replaces the email service."""
import re
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import text, update

from app import email_codes, mail
from app.db import SessionLocal
from app.models import EmailCode
from app.security import now
from tests.conftest import PASSWORD, Account, owner
from tests.test_auth import login, refresh
from tests.test_members import invite
from tests.test_status import look_again

NEW_PASSWORD = "a different long one"


class StandInBrevo:
    def __init__(self):
        self.sent, self.status, self.error = [], 201, None

    def request(self, method, url, headers, timeout, json=None):
        assert headers["api-key"] == "the-key" and url.startswith("https://api.brevo.com/v3/")
        if self.error:
            raise self.error
        if json and self.status == 201:
            self.sent.append(json)
        return httpx.Response(self.status)

    def last_code(self):
        return re.search(r"^\w{4}-\w{4}$", self.sent[-1]["textContent"], re.M).group()


@pytest.fixture
def brevo(acme, monkeypatch):
    """Email is switched on after acme signed up, so acme's address is unconfirmed until it's entered a code."""
    stand_in = StandInBrevo()
    monkeypatch.setenv("BREVO_API_KEY", "the-key")
    monkeypatch.setenv("EMAIL_FROM", "site@knowledge.example")
    monkeypatch.setattr(httpx, "request", stand_in.request)
    return stand_in


def ask_reset(api, email):
    return api.post("/v1/auth/request-password-reset", json={"email": email})


def reset(api, email, code, password=NEW_PASSWORD):
    return api.post("/v1/auth/reset-password", json={"email": email, "code": code, "password": password})


def confirm(api, account, code):
    return api.post("/v1/auth/confirm-email", json={"code": code}, headers=account.headers)


def error_code(reply):
    return reply.status_code, reply.json()["error"]["code"]


# --- A new password ---

def test_a_code_from_the_email_gives_a_new_password(api, acme, brevo):
    assert ask_reset(api, " Admin@Acme.example ").status_code == 202
    [email] = brevo.sent
    assert email["to"] == [{"email": acme.email}] and email["sender"]["email"] == "site@knowledge.example"

    assert reset(api, acme.email, brevo.last_code().lower().replace("-", " ")).status_code == 204  # typed loosely
    assert login(api, acme.email, PASSWORD).status_code == 401
    assert login(api, acme.email, NEW_PASSWORD).json()["email_confirmed"]  # the code came by email too


def test_a_reset_signs_out_every_device_at_once(api, acme, brevo):
    ask_reset(api, acme.email)
    reset(api, acme.email, brevo.last_code())
    assert refresh(api, acme.tokens["refresh_token"]).status_code == 401
    assert api.get("/v1/documents", headers=acme.headers).status_code == 401
    headers = {"Authorization": f"Bearer {login(api, acme.email, NEW_PASSWORD).json()['access_token']}"}
    assert api.get("/v1/documents", headers=headers).status_code == 200


def test_nobody_can_find_out_who_has_an_account(api, acme, brevo):
    known, unknown = ask_reset(api, acme.email), ask_reset(api, "nobody@acme.example")
    assert (known.status_code, known.content) == (unknown.status_code, unknown.content)
    assert len(brevo.sent) == 1
    wrong_code, no_account = reset(api, acme.email, "AAAA-AAAA"), reset(api, "nobody@acme.example", "AAAA-AAAA")
    assert error_code(wrong_code) == error_code(no_account) == (400, "wrong_code")
    assert wrong_code.json()["error"]["message"] == no_account.json()["error"]["message"]


def test_a_code_works_once(api, acme, brevo):
    ask_reset(api, acme.email)
    code = brevo.last_code()
    assert reset(api, acme.email, code).status_code == 204
    assert error_code(reset(api, acme.email, code, "yet another long one")) == (400, "wrong_code")


def test_a_code_stops_after_too_many_wrong_tries(api, acme, brevo):
    ask_reset(api, acme.email)
    for _ in range(5):
        assert reset(api, acme.email, "AAAA-AAAA").status_code == 400
    assert error_code(reset(api, acme.email, brevo.last_code())) == (400, "wrong_code")


def test_an_old_code_no_longer_works(api, acme, brevo):
    ask_reset(api, acme.email)
    with SessionLocal() as db:
        db.execute(update(EmailCode).values(expires_at=now() - timedelta(seconds=1)))
        db.commit()
    assert error_code(reset(api, acme.email, brevo.last_code())) == (400, "wrong_code")


def test_a_new_code_replaces_the_last_one(api, acme, brevo):
    ask_reset(api, acme.email)
    first = brevo.last_code()
    ask_reset(api, acme.email)
    assert reset(api, acme.email, first).status_code == 400
    assert reset(api, acme.email, brevo.last_code()).status_code == 204


def test_a_code_is_only_for_its_own_account_and_purpose(api, acme, zenith, brevo):
    ask_reset(api, acme.email)
    ask_reset(api, zenith.email)
    assert reset(api, acme.email, brevo.last_code()).status_code == 400
    assert confirm(api, zenith, brevo.last_code()).status_code == 400


def test_a_short_new_password_is_refused_and_keeps_the_code(api, acme, brevo):
    ask_reset(api, acme.email)
    assert reset(api, acme.email, brevo.last_code(), "short").status_code == 422
    assert reset(api, acme.email, brevo.last_code()).status_code == 204


def test_the_password_you_already_have_is_refused_and_keeps_the_code(api, acme, brevo):
    ask_reset(api, acme.email)
    assert error_code(reset(api, acme.email, "AAAA-AAAA", PASSWORD)) == (400, "wrong_code")  # says nothing without the code
    assert error_code(reset(api, acme.email, brevo.last_code(), PASSWORD)) == (400, "same_password")
    assert api.get("/v1/documents", headers=acme.headers).status_code == 200  # nobody is signed out
    assert reset(api, acme.email, brevo.last_code()).status_code == 204


def test_a_reset_also_ends_the_wait_after_wrong_passwords(api, acme, brevo):
    for _ in range(11):
        last = login(api, acme.email, "wrong")
    assert last.status_code == 429
    ask_reset(api, acme.email)
    reset(api, acme.email, brevo.last_code())
    assert login(api, acme.email, NEW_PASSWORD).status_code == 200


def test_one_address_gets_only_a_few_codes_an_hour(api, acme, brevo):
    for email in (acme.email, "nobody@acme.example"):  # the same for both, or it would give the account away
        assert [ask_reset(api, email).status_code for _ in range(6)] == [202] * 5 + [429]
    assert len(brevo.sent) == 5


def test_someone_who_has_not_joined_yet_gets_no_code(api, acme, brevo):
    """Or the code could be used instead of the admin's link."""
    ask_reset(api, acme.email)
    reset(api, acme.email, brevo.last_code())
    headers = {"Authorization": f"Bearer {login(api, acme.email, NEW_PASSWORD).json()['access_token']}"}
    api.post("/v1/members", json={"email": "new@staff.example", "role": "viewer"}, headers=headers)
    brevo.sent.clear()
    assert ask_reset(api, "new@staff.example").status_code == 202
    assert brevo.sent == []


def test_a_code_is_not_stored_as_it_is(api, acme, brevo):
    ask_reset(api, acme.email)
    with owner.connect() as connection:
        saved = connection.scalar(text("SELECT email_codes::text FROM email_codes"))
    assert brevo.last_code().replace("-", "") not in saved


# --- A new account's address ---

@pytest.fixture
def newcomer(api, brevo):
    return Account(api, "newcomer")


def test_a_new_account_confirms_its_address_first(api, newcomer, brevo, gemini):
    assert newcomer.tokens["email_confirmed"] is False
    for reply in (
        newcomer.upload(api, "a.pdf", b"%PDF-"), newcomer.ask(api, "When is the rent due?"), invite(api, newcomer),
        api.post("/v1/search", json={"query": "rent"}, headers=newcomer.headers),
    ):
        assert error_code(reply) == (403, "email_not_confirmed")

    assert brevo.sent[-1]["to"] == [{"email": newcomer.email}]
    assert error_code(confirm(api, newcomer, "AAAA-AAAA")) == (400, "wrong_code")
    assert confirm(api, newcomer, brevo.last_code()).status_code == 204
    assert newcomer.ask(api, "When is the rent due?").status_code == 200
    assert invite(api, newcomer).status_code == 201
    assert refresh(api, newcomer.tokens["refresh_token"]).json()["email_confirmed"] is True


def test_another_code_can_be_asked_for(api, newcomer, brevo):
    first = brevo.last_code()
    assert api.post("/v1/auth/request-confirmation", headers=newcomer.headers).status_code == 202
    assert confirm(api, newcomer, first).status_code == 400
    assert confirm(api, newcomer, brevo.last_code()).status_code == 204
    sent = len(brevo.sent)
    assert api.post("/v1/auth/request-confirmation", headers=newcomer.headers).status_code == 202
    assert len(brevo.sent) == sent  # nothing left to confirm


def test_an_invited_person_needs_no_code(api, newcomer, brevo, gemini):
    confirm(api, newcomer, brevo.last_code())
    sent = len(brevo.sent)
    colleague = newcomer.add_colleague(api)
    assert colleague.tokens["email_confirmed"] is True and len(brevo.sent) == sent


def test_accounts_from_before_need_no_code(api, acme, brevo):
    from alembic import command
    from alembic.config import Config

    with owner.begin() as connection:  # as if the app had just been updated
        connection.execute(text("UPDATE users SET email_confirmed_at = NULL"))
    command.downgrade(Config("alembic.ini"), "0009")
    command.upgrade(Config("alembic.ini"), "head")
    assert login(api, acme.email).json()["email_confirmed"] is True


# --- Without an email service, and when it fails ---

def test_without_email_the_app_works_as_before(api, acme, gemini):
    assert acme.tokens["email_confirmed"] is True
    assert acme.ask(api, "When is the rent due?").status_code == 200
    assert error_code(ask_reset(api, acme.email)) == (503, "email_off")


@pytest.mark.parametrize("change", [
    {"EMAIL_FROM": ""}, {"BREVO_API_KEY": ""}, {"EMAIL_FROM": "xkeysib-a-secret"},
])
def test_half_or_wrong_settings_stop_the_start_and_stay_secret(monkeypatch, change):
    for name, value in ({"BREVO_API_KEY": "a-secret", "EMAIL_FROM": "site@knowledge.example"} | change).items():
        monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match="EMAIL_FROM") as stopped:
        mail.settings()
    assert "a-secret" not in str(stopped.value)


@pytest.mark.parametrize("code, error, reason", [
    (401, None, "doesn't accept our key"), (429, None, "too often"), (400, None, "refuses"),
    (201, httpx.ConnectTimeout("slow"), "can't be reached"),
])
def test_a_failure_shows_on_the_status_page_but_not_to_the_visitor(api, acme, brevo, gemini, code, error, reason):
    assert look_again()["Email"].status == "ok"
    brevo.status, brevo.error = code, error
    assert ask_reset(api, acme.email).status_code == 202
    part = look_again()["Email"]
    assert part.status == "problem" and reason in part.detail and part.failed_share == 1


def test_a_key_that_may_only_send_is_fine_until_sending_fails(api, acme, brevo, gemini):
    brevo.status = 403  # for everything: first only the Status page asks
    assert look_again()["Email"].status == "ok"
    for _ in range(3):
        ask_reset(api, acme.email)
    assert look_again()["Email"].detail == "The email service doesn't let our key do this"


def test_the_status_page_leaves_email_out_when_it_is_off(api, gemini):
    assert "Email" not in look_again()


def test_codes_are_hard_to_guess():
    assert len(email_codes.LETTERS) ** email_codes.LENGTH > 5e11
