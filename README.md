# Event Registration System API

## Tech Stack

- Python 3.13
- FastAPI
- SQLite

## Installation

```bash
pip install -r requirements.txt
```

## Run

```bash
uvicorn main:app --reload
```

## Documentation

Swagger UI:

http://127.0.0.1:8000/docs

ReDoc:

http://127.0.0.1:8000/redoc

## Endpoints

POST /events

POST /events/{event_id}/register

GET /events

DELETE /events/{event_id}/register/{user_name}

GET /health

## Concurrency Strategy

SQLite uses BEGIN IMMEDIATE transactions to prevent race conditions.

The seat availability check and registration insertion are executed inside a single transaction to prevent overbooking when multiple users register simultaneously.

## Idempotency

A UNIQUE constraint prevents duplicate registrations for the same user and event.