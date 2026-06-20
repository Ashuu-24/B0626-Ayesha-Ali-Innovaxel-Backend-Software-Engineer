"""
main.py — FastAPI application: routes, error handlers, lifespan.

Run:
    uvicorn main:app --reload --port 8000

Interactive docs available at:
    http://127.0.0.1:8000/docs   (Swagger UI)
    http://127.0.0.1:8000/redoc  (ReDoc)
"""

from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from database import init_db
from models import (
    CancelRegistrationResponse,
    CreateEventRequest,
    CreateEventResponse,
    ErrorResponse,
    EventResponse,
    RegisterUserRequest,
    RegistrationResponse,
)
from services import (
    ConflictError,
    NotFoundError,
    ValidationError,
    cancel_registration,
    create_event,
    list_events,
    register_user,
)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    stream=sys.stdout,
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Application lifespan (startup / shutdown hooks)
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialise the database on startup."""
    logger.info("Starting up — initialising database …")
    init_db()
    yield
    logger.info("Shutting down.")


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Event Registration API",
    version="1.0.0",
    description=(
        "Production-grade event registration system with SQLite, "
        "race-condition prevention via BEGIN IMMEDIATE transactions, "
        "and idempotent duplicate handling."
    ),
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Global exception handlers — translate domain errors to HTTP responses
# ---------------------------------------------------------------------------

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Pydantic validation failures → 422 with a human-readable message."""
    errors = []
    for err in exc.errors():
        loc = " → ".join(str(l) for l in err["loc"] if l != "body")
        errors.append(f"{loc}: {err['msg']}" if loc else err["msg"])
    return JSONResponse(
        status_code=422,
        content={"error": "Validation failed", "detail": "; ".join(errors)},
    )


@app.exception_handler(NotFoundError)
async def not_found_handler(request: Request, exc: NotFoundError):
    return JSONResponse(status_code=404, content={"error": str(exc)})


@app.exception_handler(ConflictError)
async def conflict_handler(request: Request, exc: ConflictError):
    return JSONResponse(status_code=409, content={"error": str(exc)})


@app.exception_handler(ValidationError)
async def domain_validation_handler(request: Request, exc: ValidationError):
    return JSONResponse(status_code=400, content={"error": str(exc)})


@app.exception_handler(Exception)
async def generic_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s %s", request.method, request.url)
    return JSONResponse(
        status_code=500,
        content={"error": "An unexpected server error occurred.", "detail": str(exc)},
    )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

# ── 1. Create Event ────────────────────────────────────────────────────────

@app.post(
    "/events",
    response_model=CreateEventResponse,
    status_code=201,
    summary="Create a new event",
    responses={
        201: {"description": "Event created"},
        400: {"model": ErrorResponse, "description": "Validation error"},
        409: {"model": ErrorResponse, "description": "Event name already exists"},
        422: {"model": ErrorResponse, "description": "Request body schema error"},
    },
    tags=["Events"],
)
async def api_create_event(payload: CreateEventRequest):
    """
    Create an event.

    - **name**: must be unique across all events (case-sensitive)
    - **total_seats**: must be ≥ 1
    - **event_date**: must be in the future; must include a UTC offset
      (e.g. `2026-09-01T10:00:00Z` or `2026-09-01T15:30:00+05:30`)
    """
    result = create_event(
        name=payload.name,
        total_seats=payload.total_seats,
        event_date=payload.event_date,
    )
    return CreateEventResponse(**result)


# ── 2. List Events ─────────────────────────────────────────────────────────

@app.get(
    "/events",
    response_model=list[EventResponse],
    summary="List all events",
    responses={
        200: {"description": "List of events with live seat counts"},
    },
    tags=["Events"],
)
async def api_list_events(
    sort_by_date: Optional[str] = Query(
        default=None,
        pattern="^(asc|desc)$",
        description="Sort order for event_date: 'asc' or 'desc'",
    ),
    filter_upcoming: bool = Query(
        default=False,
        description="When true, only return events whose date is in the future",
    ),
):
    """
    List events with dynamically computed `available_seats` and
    `total_registrations`.

    Query parameters:
    - **sort_by_date**: `asc` or `desc`
    - **filter_upcoming**: `true` / `false`
    """
    rows = list_events(sort_by_date=sort_by_date, filter_upcoming=filter_upcoming)
    return [EventResponse(**row) for row in rows]


# ── 3. Register User ───────────────────────────────────────────────────────

@app.post(
    "/events/{event_id}/register",
    response_model=RegistrationResponse,
    status_code=201,
    summary="Register a user for an event",
    responses={
        201: {"description": "Registration created"},
        400: {"model": ErrorResponse, "description": "Event has already passed"},
        404: {"model": ErrorResponse, "description": "Event not found"},
        409: {"model": ErrorResponse, "description": "Already registered or event full"},
        422: {"model": ErrorResponse, "description": "Request body schema error"},
    },
    tags=["Registrations"],
)
async def api_register_user(
    event_id: int = Path(..., gt=0, description="Target event ID"),
    payload: RegisterUserRequest = ...,
):
    """
    Register a user for an event.

    **Concurrency guarantee**: uses a `BEGIN IMMEDIATE` SQLite transaction so
    that simultaneous requests for the last seat cannot both succeed.
    The seat check and the INSERT are one atomic operation.

    **Idempotency**: if the same `user_name` retries after a network timeout
    the system returns 409 Conflict — no duplicate row or bad state is created.
    """
    result = register_user(event_id=event_id, user_name=payload.user_name)
    return RegistrationResponse(**result)


# ── 4. Cancel Registration ─────────────────────────────────────────────────

@app.delete(
    "/events/{event_id}/register/{user_name}",
    response_model=CancelRegistrationResponse,
    summary="Cancel a registration",
    responses={
        200: {"description": "Registration cancelled"},
        404: {"model": ErrorResponse, "description": "Event or registration not found"},
        409: {"model": ErrorResponse, "description": "Registration already cancelled"},
    },
    tags=["Registrations"],
)
async def api_cancel_registration(
    event_id: int = Path(..., gt=0, description="Target event ID"),
    user_name: str = Path(..., min_length=1, description="Registered user name"),
):
    """
    Cancel a user's registration.

    The seat is freed immediately and becomes available to other users.
    The operation is a soft-delete — history is preserved and the user
    may re-register later.
    """
    result = cancel_registration(event_id=event_id, user_name=user_name)
    return CancelRegistrationResponse(**result)


# ── Health check ───────────────────────────────────────────────────────────

@app.get("/health", include_in_schema=False)
async def health():
    return {"status": "ok"}
