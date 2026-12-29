# Horizon reservations

Reservation and operations system for Horizon Tours. New here? Start with the
[review brief](docs/review-brief.md). See also
[architecture, plan and decisions](docs/architecture-and-plan.md).

Built so far: the reservation engine, all six GetYourGuide functions, the background
worker, staff commands and the sandbox setup. Certification comes next.

## Development

Needs [uv](https://docs.astral.sh/uv/) and PostgreSQL 16. Tests expect a database
`horizon_test` owned by user `horizon` with password `horizon` on localhost. To use another,
set `HORIZON_TEST_DATABASE_URL`. **Tests wipe that database**, so its name must end in `_test`.

```bash
uv sync
```

```bash
uv run pytest
```

Faster, with test files running side by side (needs permission to create databases and roles):

```bash
./scripts/test.sh
```

To run the application, copy `.env.example` to `.env`, fill it in, then prepare the database:

```bash
uv run alembic upgrade head
```

```bash
uv run horizon label-database
```

Add synthetic products and departures:

```bash
uv run horizon load setup/synthetic.toml --by me
```

```bash
uv run uvicorn --factory horizon.app:create_app
```

In a second terminal, the background worker:

```bash
uv run horizon worker
```

## GetYourGuide endpoints

| Endpoint | Status |
|---|---|
| `GET /1/get-availabilities/` | Built |
| `POST /1/reserve/` | Built |
| `POST /1/cancel-reservation/` | Built |
| `POST /1/book/` | Built |
| `POST /1/cancel-booking/` | Built |
| Notify availability (we call GetYourGuide) | Built, off by default |

Every answer is HTTP 200 with either `data` or `errorCode`. Each request is recorded in
`api_exchanges` with personal data removed. An `INTERNAL_SYSTEM_FAILURE` message contains the
`request_id` to look up there and in the application log.

## Daily use

See the [runbook](docs/runbook.md) for staff commands, the worker and troubleshooting, and
[hosting](docs/hosting.md) for putting the sandbox online.

## GetYourGuide models

`src/horizon/channels/gyg/generated` is generated from the specs in `openapi/`. Do not edit it.
After updating a spec, run:

```bash
./scripts/generate_models.sh
```
