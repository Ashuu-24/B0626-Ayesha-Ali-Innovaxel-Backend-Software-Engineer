"""
models.py — Pydantic v2 request/response schemas.

All datetime fields are timezone-aware (UTC).  We accept ISO-8601 strings from
clients and normalise them to UTC internally before writing to SQLite (which
stores text).  This avoids the classic "naive datetime comparison" bug where a
future check silently compares apples to oranges.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    """Convert any timezone-aware dt to UTC; raise if naive."""
    if dt.tzinfo is None:
        raise ValueError(
            "event_date must be timezone-aware (e.g. '2025-12-01T10:00:00Z' or "
            "'2025-12-01T10:00:00+05:30'). Naive datetimes are rejected to prevent "
            "silent timezone bugs."
        )
    return dt.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Event schemas
# ---------------------------------------------------------------------------

class CreateEventRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255, description="Unique event name")
    total_seats: int = Field(..., gt=0, description="Capacity; must be > 0")
    event_date: datetime = Field(..., description="Future date (timezone-aware ISO-8601)")

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name cannot be blank")
        return v

    @field_validator("event_date", mode="after")
    @classmethod
    def must_be_future(cls, v: datetime) -> datetime:
        v = _ensure_utc(v)
        if v <= _utcnow():
            raise ValueError("event_date must be in the future (UTC)")
        return v


class EventResponse(BaseModel):
    id: int
    name: str
    total_seats: int
    event_date: str          # ISO-8601 UTC string
    created_at: str
    available_seats: int
    total_registrations: int


class CreateEventResponse(BaseModel):
    id: int
    message: str


# ---------------------------------------------------------------------------
# Registration schemas
# ---------------------------------------------------------------------------

class RegisterUserRequest(BaseModel):
    user_name: str = Field(..., min_length=1, max_length=255)

    @field_validator("user_name", mode="before")
    @classmethod
    def strip_user_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("user_name cannot be blank")
        return v


class RegistrationResponse(BaseModel):
    id: int
    event_id: int
    user_name: str
    registered_at: str
    message: str


class CancelRegistrationResponse(BaseModel):
    message: str
    event_id: int
    user_name: str
    cancelled_at: str


# ---------------------------------------------------------------------------
# Generic error envelope
# ---------------------------------------------------------------------------

class ErrorResponse(BaseModel):
    error: str
    detail: Optional[str] = None
