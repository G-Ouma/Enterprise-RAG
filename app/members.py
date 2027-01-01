"""Who belongs to the organisation, and what they may do. For admins only.

These tables have no row-level security, because sign-in reads them before the organisation is known. So every query here
names the admin's own organisation.
"""
from datetime import datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import Admin, Db, Email, Role, check_confirmed
from app.config import INVITATION_DAYS, INVITATIONS_PER_ADMIN
from app.errors import ApiError
from app.limits import limit
from app.models import Invitation, Membership, User
from app.paging import after, make_cursor
from app.security import now, secrets, token_hash

router = APIRouter(prefix="/members", tags=["members"])


class MemberOut(BaseModel):
    user_id: UUID
    email: str
    role: Role
    joined: bool  # false until they've used their invitation
    created_at: datetime


class MemberPage(BaseModel):
    items: list[MemberOut]
    next_cursor: str | None


class NewMember(BaseModel):
    email: Email
    role: Role


class Invited(MemberOut):
    invitation_token: str  # shown this once: pass it on in a link to /#join=<token>
    expires_at: datetime


class RoleChange(BaseModel):
    role: Role


def describe(user: User, membership: Membership) -> dict:
    return {
        "user_id": user.id, "email": user.email, "role": membership.role, "joined": user.password_hash is not None,
        "created_at": user.created_at,
    }


def find_member(db: Session, org_id: UUID, user_id: UUID) -> tuple[User, Membership]:
    found = db.execute(
        select(User, Membership).join(Membership, Membership.user_id == User.id)
        .where(Membership.org_id == org_id, User.id == user_id)
    ).first()
    if not found:
        raise ApiError(404, "not_found", "That person isn't a member of your organisation.")
    return found


def keep_an_admin(db: Session, org_id: UUID, user_id: UUID) -> None:
    """Refuse if nobody but this person could manage the organisation. Holds the admins' rows until the transaction
    ends, so that two admins can't remove each other at the same moment.
    """
    admins = db.scalars(
        select(Membership.user_id).join(User, User.id == Membership.user_id)
        .where(Membership.org_id == org_id, Membership.role == "admin", User.password_hash.is_not(None))
        .order_by(Membership.user_id)
        .with_for_update(of=Membership)
    ).all()
    if admins == [user_id]:
        raise ApiError(409, "last_admin", "Your organisation needs an admin. Make someone else an admin first.")


@router.get("")
def list_members(
    member: Admin, db: Db, limit: Annotated[int, Query(ge=1, le=100)] = 20, cursor: str | None = None
) -> MemberPage:
    query = (
        select(User, Membership).join(Membership, Membership.user_id == User.id).where(Membership.org_id == member.org_id)
    )
    if cursor:
        query = query.where(after(cursor, User.created_at, User.id))
    found = db.execute(query.order_by(User.created_at.desc(), User.id).limit(limit + 1)).all()
    page = found[:limit]
    return MemberPage(
        items=[MemberOut(**describe(*row)) for row in page],
        next_cursor=make_cursor(page[-1].User.created_at, page[-1].User.id) if len(found) > limit else None,
    )


@router.post("", status_code=201)
def add_member(body: NewMember, member: Admin, db: Db) -> Invited:
    """Invite someone. They join with the token you get back. Inviting them again replaces an unused one."""
    check_confirmed(member)
    limit("invitation", member.user_id, INVITATIONS_PER_ADMIN)
    user = db.scalar(select(User).where(func.lower(User.email) == body.email).with_for_update())
    if user:
        membership = db.get(Membership, (member.org_id, user.id))
        if not membership:
            raise ApiError(409, "email_taken", "There is already an account with that email.")
        if user.password_hash:
            raise ApiError(409, "already_a_member", "That person is already a member.")
        membership.role = body.role
        db.execute(delete(Invitation).where(Invitation.user_id == user.id))
    else:
        user = User(email=body.email)
        db.add(user)
        try:
            db.flush()
        except IntegrityError:  # invited or signed up a moment ago
            raise ApiError(409, "email_taken", "There is already an account with that email.") from None
        membership = Membership(org_id=member.org_id, user_id=user.id, role=body.role)
        db.add(membership)
    db.flush()
    token = secrets.token_urlsafe(32)
    expires = now() + timedelta(days=INVITATION_DAYS)
    db.add(Invitation(token_hash=token_hash(token), org_id=member.org_id, user_id=user.id, expires_at=expires))
    db.commit()
    return Invited(**describe(user, membership), invitation_token=token, expires_at=expires)


@router.patch("/{user_id}")
def change_role(user_id: UUID, body: RoleChange, member: Admin, db: Db) -> MemberOut:
    """Takes effect at once, also for someone who is signed in."""
    if body.role != "admin":
        keep_an_admin(db, member.org_id, user_id)
    user, membership = find_member(db, member.org_id, user_id)
    membership.role = body.role
    db.commit()
    return MemberOut(**describe(user, membership))


@router.delete("/{user_id}", status_code=204)
def remove_member(user_id: UUID, member: Admin, db: Db) -> None:
    """Sign them out and delete their account and conversations. The documents they uploaded stay."""
    keep_an_admin(db, member.org_id, user_id)
    user, _ = find_member(db, member.org_id, user_id)
    db.delete(user)
    db.commit()
