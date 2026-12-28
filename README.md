# Horizon reservations

Reservation and operations system for Horizon Tours. See
[architecture, plan and decisions](docs/architecture-and-plan.md).

Built so far: the reservation engine. The GetYourGuide endpoints are not built yet.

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

To run the application, copy `.env.example` to `.env`, fill it in, then prepare the database:

```bash
uv run alembic upgrade head
```

```bash
uv run horizon label-database
```

## Raising or lowering seats

The limit belongs to the vehicle, so every product sharing it changes. Dates and times are local.

```bash
uv run horizon seats HT-TEST-LAKE 2027-01-15 08:00 --lower 4 --by dana --reason "Seats given to another operator"
```

Use `--raise N`, `--lower N` or `--set N`.

## GetYourGuide models

`src/horizon/channels/gyg/generated` is generated from the specs in `openapi/`. Do not edit it.
After updating a spec, run:

```bash
./scripts/generate_models.sh
```
