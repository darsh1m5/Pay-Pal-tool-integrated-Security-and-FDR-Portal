"""Sign in and current user."""

import time
from collections import defaultdict, deque
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit import write_audit
from app.config import settings
from app.db import get_db
from app.models import AuditEntity, User
from app.schemas import LoginIn, LoginOut, UserOut
from app.security import CurrentUser, create_access_token, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])

MAX_FAILURES = 5
WINDOW_SECONDS = 300
# Failed sign-ins per (client address, email). Held in memory, so it is per process.
_failures: dict[tuple[str, str], deque[float]] = defaultdict(deque)


def _recent_failures(key: tuple[str, str]) -> deque[float]:
    cutoff = time.monotonic() - WINDOW_SECONDS
    attempts = _failures[key]
    while attempts and attempts[0] < cutoff:
        attempts.popleft()
    return attempts


@router.get("/config")
def auth_config() -> dict[str, bool]:
    """Public: lets the sign-in screen decide whether to offer the demo logins."""
    return {"demo_mode": settings.demo_mode}


@router.post("/login", response_model=LoginOut)
def login(body: LoginIn, request: Request, db: Annotated[Session, Depends(get_db)]) -> LoginOut:
    email = body.email.strip().lower()
    key = (request.client.host if request.client else "", email)
    attempts = _recent_failures(key)
    if len(attempts) >= MAX_FAILURES:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed sign-ins. Try again in a few minutes.",
        )
    user = db.scalar(select(User).where(func.lower(User.email) == email))
    if user is None or not user.is_active or not verify_password(body.password, user.password_hash):
        attempts.append(time.monotonic())
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Email or password is incorrect")
    _failures.pop(key, None)
    write_audit(db, actor=user, action="auth.login", entity=AuditEntity.auth, entity_id=user.id)
    db.commit()
    return LoginOut(access_token=create_access_token(user), user=UserOut.model_validate(user))


@router.get("/me", response_model=UserOut)
def me(user: CurrentUser) -> UserOut:
    return UserOut.model_validate(user)
