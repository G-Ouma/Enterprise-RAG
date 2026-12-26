"""Signing up, signing in, and knowing who is asking."""
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator, BaseModel, Field, StringConstraints
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import ACCESS_TOKEN_MINUTES, REFRESH_TOKEN_DAYS
from app.db import get_db, organisation_session
from app.errors import ApiError
from app.models import Membership, Organisation, RefreshToken, User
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


class Registration(BaseModel):
    organisation_name: OrganisationName
    email: Email
    password: str = Field(min_length=10, max_length=200)


class Credentials(BaseModel):
    email: Email
    password: str = Field(max_length=200)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(max_length=200)


class Tokens(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = ACCESS_TOKEN_MINUTES * 60


class Registered(Tokens):
    organisation_id: UUID
    user_id: UUID


@dataclass(frozen=True)
class Member:
    org_id: UUID
    user_id: UUID
    role: str


def issue_tokens(db: Session, org_id: UUID, user_id: UUID) -> Tokens:
    refresh = secrets.token_urlsafe(32)
    expires = now() + timedelta(days=REFRESH_TOKEN_DAYS)
    db.add(RefreshToken(token_hash=token_hash(refresh), org_id=org_id, user_id=user_id, expires_at=expires))
    return Tokens(access_token=make_access_token(org_id, user_id), refresh_token=refresh)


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


Editor = Annotated[Member, Depends(editor_only)]

# Use this for all customer data: the session can only see the member's own organisation.
OrganisationDb = Annotated[Session, Depends(get_organisation_db)]


@router.post("/register", status_code=201)
def register(body: Registration, db: Db) -> Registered:
    organisation = Organisation(name=body.organisation_name)
    user = User(email=body.email, password_hash=hash_password(body.password))
    db.add_all([organisation, user])
    try:
        db.flush()
    except IntegrityError:
        raise ApiError(409, "email_taken", "There is already an account with that email.") from None
    db.add(Membership(org_id=organisation.id, user_id=user.id, role="admin"))
    db.flush()
    tokens = issue_tokens(db, organisation.id, user.id)
    db.commit()
    return Registered(**tokens.model_dump(), organisation_id=organisation.id, user_id=user.id)


@router.post("/login")
def login(body: Credentials, db: Db) -> Tokens:
    user = db.scalar(select(User).where(func.lower(User.email) == body.email))
    matches = password_matches(body.password, user.password_hash if user else NOBODY)
    # A user has one organisation until milestone 7 adds member management.
    membership = db.scalar(select(Membership).where(Membership.user_id == user.id)) if user and matches else None
    if not membership:
        raise ApiError(401, "wrong_credentials", "That email and password don't match.")
    tokens = issue_tokens(db, membership.org_id, membership.user_id)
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
    tokens = issue_tokens(db, saved.org_id, saved.user_id)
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
