"""Signing up, signing in, and knowing who is asking."""
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator, BaseModel, Field, StringConstraints
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import (
    ACCESS_TOKEN_MINUTES, REFRESH_TOKEN_DAYS, SIGN_INS_PER_ADDRESS, SIGN_INS_PER_EMAIL, SIGN_UPS_PER_ADDRESS,
)
from app.db import get_db, organisation_session
from app.errors import ApiError
from app.limits import ClientAddress, forget, limit
from app.models import Invitation, Membership, Organisation, RefreshToken, User
from app.security import (
    NOBODY, hash_password, make_access_token, now, password_matches, read_access_token, secrets, token_hash,
)

router = APIRouter(prefix="/auth", tags=["auth"])
bearer = HTTPBearer(auto_error=False)
Db = Annotated[Session, Depends(get_db)]


def no_nul(value: str) -> str:
    if "\0" in value:  # PostgreSQL text can't hold it
        raise ValueError("contains a character that isn't allowed")
    return value


Email = Annotated[
    str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$"),
    AfterValidator(no_nul),
]
OrganisationName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100), AfterValidator(no_nul)
]
NewPassword = Annotated[str, Field(min_length=10, max_length=200)]
Role = Literal["admin", "editor", "viewer"]


class Registration(BaseModel):
    organisation_name: OrganisationName
    email: Email
    password: NewPassword


class Credentials(BaseModel):
    email: Email
    password: str = Field(max_length=200)


class Acceptance(BaseModel):
    token: str = Field(max_length=200)
    email: Email
    password: NewPassword


class RefreshRequest(BaseModel):
    refresh_token: str = Field(max_length=200)


class Tokens(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = ACCESS_TOKEN_MINUTES * 60
    role: Role  # so that an app can hide what this person can't do


class Registered(Tokens):
    organisation_id: UUID
    user_id: UUID


@dataclass(frozen=True)
class Member:
    org_id: UUID
    user_id: UUID
    role: str


def issue_tokens(db: Session, membership: Membership) -> Tokens:
    org_id, user_id = membership.org_id, membership.user_id
    refresh = secrets.token_urlsafe(32)
    expires = now() + timedelta(days=REFRESH_TOKEN_DAYS)
    db.add(RefreshToken(token_hash=token_hash(refresh), org_id=org_id, user_id=user_id, expires_at=expires))
    return Tokens(access_token=make_access_token(org_id, user_id), refresh_token=refresh, role=membership.role)


def current_member(
    request: Request, db: Db, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
) -> Member:
    found = read_access_token(credentials.credentials) if credentials else None
    # The role comes from the database, so removing or changing a member takes effect at once.
    membership = db.get(Membership, found) if found else None
    db.commit()  # give the connection back before the request opens its own session
    if not membership:
        raise ApiError(401, "not_signed_in", "Sign in to continue.")
    member = Member(membership.org_id, membership.user_id, membership.role)
    request.state.member = member  # for the request log
    return member


CurrentMember = Annotated[Member, Depends(current_member)]


def get_organisation_db(member: CurrentMember) -> Iterator[Session]:
    with organisation_session(member.org_id) as db:
        yield db


def editor_only(member: CurrentMember) -> Member:
    if member.role not in ("admin", "editor"):
        raise ApiError(403, "role_too_low", "Only an editor or admin can do this.")
    return member


def admin_only(member: CurrentMember) -> Member:
    if member.role != "admin":
        raise ApiError(403, "role_too_low", "Only an admin can do this.")
    return member


Editor = Annotated[Member, Depends(editor_only)]
Admin = Annotated[Member, Depends(admin_only)]

# Use this for all customer data: the session can only see the member's own organisation.
OrganisationDb = Annotated[Session, Depends(get_organisation_db)]


@router.post("/register", status_code=201)
def register(body: Registration, db: Db, address: ClientAddress) -> Registered:
    limit("sign-up address", address, SIGN_UPS_PER_ADDRESS)
    organisation = Organisation(name=body.organisation_name)
    user = User(email=body.email, password_hash=hash_password(body.password))
    db.add_all([organisation, user])
    try:
        db.flush()
    except IntegrityError:
        raise ApiError(409, "email_taken", "There is already an account with that email.") from None
    membership = Membership(org_id=organisation.id, user_id=user.id, role="admin")
    db.add(membership)
    db.flush()
    tokens = issue_tokens(db, membership)
    db.commit()
    return Registered(**tokens.model_dump(), organisation_id=organisation.id, user_id=user.id)


@router.post("/login")
def login(body: Credentials, db: Db, address: ClientAddress) -> Tokens:
    # Counted before the password is checked, so that many guesses at the same moment can't slip through.
    limit("sign-in address", address, SIGN_INS_PER_ADDRESS)
    limit("sign-in", body.email, SIGN_INS_PER_EMAIL)
    user = db.scalar(select(User).where(func.lower(User.email) == body.email))
    matches = password_matches(body.password, user and user.password_hash or NOBODY)
    # Members are only ever added with a new account, so a user has one organisation.
    membership = db.scalar(select(Membership).where(Membership.user_id == user.id)) if user and matches else None
    if not membership:
        raise ApiError(401, "wrong_credentials", "That email and password don't match.")
    tokens = issue_tokens(db, membership)
    db.commit()
    forget("sign-in", body.email)
    return tokens


@router.post("/accept-invitation")
def accept_invitation(body: Acceptance, db: Db) -> Tokens:
    """Choose a password with the link from an admin. The link works once."""
    invitation = db.get(Invitation, token_hash(body.token))
    user = db.get(User, invitation.user_id, with_for_update=True) if invitation else None
    # Deleting it says whether it's still there: someone else may have used or replaced it a moment ago.
    unused = user and db.execute(delete(Invitation).where(Invitation.token_hash == invitation.token_hash)).rowcount
    if not unused or invitation.expires_at < now():
        raise ApiError(400, "invalid_invitation", "This link no longer works. Ask your admin for a new one.")
    if user.email.lower() != body.email:
        raise ApiError(400, "wrong_email", "This link was made for another email address. Enter the one your admin used.")
    user.password_hash = hash_password(body.password)
    tokens = issue_tokens(db, db.get(Membership, (invitation.org_id, invitation.user_id)))
    db.commit()
    return tokens


@router.post("/refresh")
def refresh(body: RefreshRequest, db: Db) -> Tokens:
    """Swap a refresh token for a new pair. Each one works once."""
    saved = db.get(RefreshToken, token_hash(body.refresh_token), with_for_update=True)
    if saved and saved.revoked_at:
        # A used token coming back means someone has a copy, so every session of this member ends.
        db.execute(
            update(RefreshToken)
            .where(
                RefreshToken.org_id == saved.org_id, RefreshToken.user_id == saved.user_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=now())
        )
        db.commit()
    if not saved or saved.revoked_at or saved.expires_at < now():
        raise ApiError(401, "invalid_refresh_token", "Sign in again to continue.")
    saved.revoked_at = now()
    tokens = issue_tokens(db, db.get(Membership, (saved.org_id, saved.user_id)))
    db.commit()
    return tokens


@router.post("/logout", status_code=204)
def logout(body: RefreshRequest, member: CurrentMember, db: Db) -> None:
    db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.token_hash == token_hash(body.refresh_token),
            RefreshToken.org_id == member.org_id, RefreshToken.user_id == member.user_id,
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=now())
    )
    db.commit()
