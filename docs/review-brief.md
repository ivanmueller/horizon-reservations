# Review brief: Horizon Tours reservation system

Written 2026-12-29 for an independent review. It describes commit `c4dceb8` on branch `claude/cool-wright-t3dmog`. Where this brief and the code disagree, trust the code and report it.

**Reviewed the same day.** Several points below have changed since: see the [response to the review](review-response.md).

**Hosting has changed too:** the sandbox now keeps its database on Fly.io, so Supabase is optional. See [hosting](hosting.md).

## 1. Goal

Horizon Tours runs tours and shuttles in the Canadian Rockies. It wants its own reservation system. The first objective is GetYourGuide's (GYG) **single-supplier API integration and certification**. Viator and direct website sales come later.

**The owner's priorities now:** quickest, easiest and cheapest way to get it running and tested. Scaling and risk reduction come after testing.

**Fixed rules**

- No live products, and no changes to existing bookings, during development.
- Synthetic data only. No secrets in the code.
- The reservation engine must not depend on GYG.
- Simple, auditable, maintainable.

## 2. Where we are

| Phase | State |
|---|---|
| 0. Foundation | Done |
| 1. Reservation engine | Done |
| 2. GYG availability and reservations | Done |
| 3. GYG bookings | Done |
| 4. Notifications, worker, staff commands | Done |
| **5. Sandbox online, GYG self-tests** | **Code ready. Nothing deployed: waiting for the owner's accounts** |
| 6. Production and GYG certification | Not started |
| 7. Real products | Not started; the owner approves each one |

**Tested:** 264 automated tests pass, locally and in GitHub Actions, against PostgreSQL 16. They cover simultaneous requests, retries, amendments, expiry, every documented error code and every notification trigger. The container also ran locally with the sandbox settings.

**Not tested:** anything involving the real GYG, Fly.io or Supabase. GYG has never called this system, and it has never called GYG.

## 3. How it works

```
GetYourGuide ──HTTPS + Basic Auth──▶ channels/gyg ──▶ engine ──▶ PostgreSQL
GetYourGuide ◀── seat updates ── worker ◀── notification_outbox ─────┘
```

Python 3.13, FastAPI, SQLAlchemy, Alembic, PostgreSQL. About 3,300 lines, excluding the models generated from GYG's specs.

| Where | What |
|---|---|
| `src/horizon/engine/inventory.py` | Seats, locking, staff changes |
| `src/horizon/engine/reservations.py` | Hold, book, cancel, duplicates |
| `src/horizon/engine/outbox.py` | Which seat changes a channel must hear about |
| `src/horizon/channels/gyg/` | GYG's endpoints, login, errors, notifications |
| `src/horizon/worker.py`, `retention.py` | Background work, data clean-up |
| `src/horizon/cli.py`, `setup_file.py` | Staff commands, loading schedules |
| `src/horizon/release.py`, `scripts/`, `fly.toml` | Deployment |
| `migrations/` | Database schema |

**Key decisions**

1. **Seats belong to a vehicle run.** Products sharing a bus share its seats. Available = limit − confirmed − held, calculated each time, with no stored counter.
2. **One lock per change.** Every seat change locks the run's row first. One transaction changes only one run.
3. **Holds last 60 minutes**, plus 5 unadvertised minutes. An expired hold stops counting even if the worker is down.
4. **Retry or amendment?** A hash of departure and passenger counts decides. Same hash: return the original. Different hash: a new hold. Unique database indexes back this up.
5. **Notifications are saved with the change**, in one transaction, and sent later with the seat count at that moment.
6. **GYG's format:** always HTTP 200, with either `data` or `errorCode`.
7. **Alberta time is UTC−06:00 all year** from 2026. The application refuses to start with older timezone data.
8. **Environments cannot mix:** each database is labelled, and only production may use GYG's production address.

Full reasoning: [architecture and plan](architecture-and-plan.md). Operation: [runbook](runbook.md). Going online: [sandbox setup](hosting.md).

## 4. Suggested costs

US dollars a month, before tax. Prices were read on the providers' pages on 2026-12-29.

| Stage | Setup | Cost |
|---|---|---|
| **1. Now: sandbox and GYG self-tests** | One 512 MB Fly.io server in Toronto (about $4), Supabase Free in Canada ($0) | **$0–5** |
| **2. First real product** | Two Fly.io servers (about $8), Supabase Pro ($25, includes a database server with 1 GB memory and 8 GB disk), storage for our own hourly backups (allowance of $2) | **about $35** |
| **3. Only if needed** | Larger database (+$5); restore to any moment (+$100); a provider with a database uptime guarantee | **decide from real use** |

**Suggestion:** pay for stage 1 only. Move to stage 2 just before production certification, because GYG also tests production. Buy nothing from stage 3 yet.

- Fly.io's $5 monthly allowance needs a card and applies only to personal accounts. A company account pays the $4.
- Stage 2 is cheaper than an earlier $45 estimate because the worker now runs inside the web server and the database starts one size smaller.
- An earlier Google Cloud design was dropped at about $85 for the sandbox and $190 for production. It is still in git at `3f77e03`.
- Keeping the sandbox online next to production adds about $4.
- Not included: domain name, GYG's commission, paid support, and GitHub charges if a private repository exceeds its free build minutes.

## 5. Known gaps and risks

**Could affect certification or customers**

1. **Contact-only changes.** If GYG sends a new reserve and book when only names or contact details change, we return the original booking. If GYG then cancels "the old one", the customer loses their only booking. This is question 2 for GYG in the plan; **no question has been sent yet**.
2. **Amendments on a full bus.** New seats are held before the old ones are released, so even going from 3 to 2 passengers can fail.
3. **GYG's own examples break its spec** by leaving out required fields. We accept both forms.
4. **Product mapping** between GYG options and our products is not filled in. The owner will do it after testing.

**Accepted for the sandbox, to fix before real bookings**

5. **No backups** on Supabase Free. Pro has daily ones, so up to a day could be lost. The hourly backup in stage 2 is not built.
6. **Uptime.** GYG requires 99.8%. One server is a single point of failure, and Supabase guarantees uptime only on its Enterprise plan. Stage 2 does not solve the database part.
7. **One database account.** The sandbox application uses the administrator account. A limited account is built and tested but not switched on.
8. **Database certificate not verified.** The connection uses encryption if the server offers it, but neither requires it nor checks the server's identity (`sslmode` is not set).
9. **No alerts.** `/health` and `/health/worker` exist, but nothing watches them.
10. **Staff have only a command line.** They need a simple web page, which is not built.

**Smaller points**

11. Tests run on PostgreSQL 16. Supabase may create a newer version.
12. Changing GYG's password without downtime works in the application, but `deploy_sandbox.sh` does not pass on the previous password.
13. Each server can open up to 20 database connections, against a limit of 60 on Supabase's smallest sizes. Two servers fit, but replacing both at once may not.
14. GitHub Actions are pinned to version tags, not exact commits.
15. The repository is **public**. The owner describes the system as proprietary and should probably make it private.

**Not in this release:** private and charter tours (part 2), Viator, website booking, payments, add-ons, ticket redemption.

## 6. What to review

Please rank findings by severity. Give the file, line and a concrete sequence of events that causes the problem. Say what you ran and what you only read.

**Most important**

1. **Can a bus be oversold?** Look for a path that changes seats without `changing_run`, or a race between hold, expiry, booking, cancellation and a seat change.
2. **Can a booking be lost, duplicated or wrongly cancelled?** Try repeated, late and out-of-order `reserve`, `book` and `cancel` calls, and risk 1 above.
3. **Does it match GYG's contract?** Compare `channels/gyg/` with `openapi/` and [GYG's documentation](https://integrator.getyourguide.com/llms.txt), especially error codes and when each applies.
4. **Can personal data or passwords leak** through logs, error messages, `api_exchanges`, GitHub's output or Supabase's web API?

**Also useful**

5. Can a notification be missed, or can we exceed GYG's limit of 1,000 requests in 10 minutes?
6. Will `deploy_sandbox.sh`, `release.sh` and `fly.toml` work on a first deployment?
7. Is anything more complicated than it needs to be?
8. Are the costs in section 4 right, and is there a simpler or cheaper way to reach GYG's self-tests?

**Please do not** deploy, contact GYG, create accounts, or use real customer data.

**To run the tests**, see [Development](../README.md#development). They erase the database they use, so give them a separate one.
