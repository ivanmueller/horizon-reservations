# Horizon Tours reservation system: architecture, plan and decisions

Status: **approved 2026-12-28. Phases 0 to 4 are built; phase 5 (sandbox hosting) is ready to switch on.** See also the [runbook](runbook.md) and [sandbox setup](hosting.md).
Based on the GetYourGuide (GYG) Supplier API docs, change log version 49, and both OpenAPI specs, read 2026-12-28 UTC.

1. [Decisions](#1-decisions)
2. [Findings that shaped the design](#2-findings-that-shaped-the-design)
3. [Architecture](#3-architecture)
4. [Database](#4-database)
5. [Reservation engine rules](#5-reservation-engine-rules)
6. [The six GYG functions](#6-the-six-gyg-functions)
7. [Security, audit and privacy](#7-security-audit-and-privacy)
8. [Environments](#8-environments)
9. [Testing](#9-testing)
10. [Implementation plan](#10-implementation-plan)
11. [Questions for GYG](#11-questions-for-gyg)

---

## 1. Decisions

**Decided by Horizon:**

- **B1:** a fixed number of seats per departure, which staff can raise or lower at any time.
- **B4:** private and charter tours will be sold through GYG, in part 2, after the first release.
- **B5:** no part-route trips and no separately chosen returns. One departure uses one vehicle run.
- **T2:** delegated ("smartest and fastest"). `datamodel-code-generator` was tried on both GYG specs and works.
- **T3:** quickest, easiest and cheapest first; scaling and risks after testing. Replaces the earlier Google Cloud choice.

**Using the recommended default unless you say otherwise:** all other rows below. Those with business consequences are B3, B6, B7, B8, B9, B10 and B11.

"Blocks" is the first phase that cannot finish without the answer.

### Business decisions

| # | Question | Recommendation | Why | Blocks |
|---|---|---|---|---|
| B1 | How are non-GYG bookings (website, phone, Viator, any current system) kept from overselling the same seats at launch? | **Give this system a fixed seat allotment per departure**, and reduce the other systems by the same number. Move to one shared inventory as each channel is integrated. | Until every channel writes here, this system cannot see their sales. An allotment is the only safe option that needs no extra software. | Go-live |
| B2 | Which GYG options will be connected? For each: start times, seasons, capacity, passenger categories and ages, minimum and maximum party size, cut-off. | Fill in the [product mapping table](#product-mapping-table). | GYG requires one product ID per tour option. | Go-live (tests use synthetic products) |
| B3 | Does every product start at a fixed time, or are some "valid any time that day"? | **Fixed start times only** (GYG "time point"). | A single supplier only has to test the configurations it uses. | Phase 2 |
| B4 | Will private or charter tours, priced per vehicle, be sold through GYG? | **Not in the first release** (individual pricing only). | Group products count availability in groups, not seats, which adds rules and test cases. | Phase 2 |
| B5 | Do shuttle passengers ever occupy a seat for only part of a run (A→B, then resold B→C), or choose their return time separately? | **Assume no**: one departure uses one vehicle run from start to finish. | If yes, a departure must consume several runs. This is the most expensive assumption to change later. | Phase 1 |
| B6 | Do infants take a seat? | **Yes, everyone takes a seat.** | It is the conservative choice, and GYG's single vacancy number cannot distinguish them. | Phase 1 |
| B7 | Can children or infants be booked without an adult? | **No.** | Please confirm this matches your policy. | Phase 2 |
| B8 | Who controls prices? | **Keep prices in the GYG Supplier Portal for now.** We record the retail price GYG sends with each booking. | Price over API is optional. Once enabled, a missing price makes that slot unbookable. | Phase 2 |
| B9 | One ticket per person or one per booking? | **One unique QR code per person.** | GYG requires unique tickets per person. Its alternative is one `COLLECTIVE` ticket per booking. | Phase 3 |
| B10 | Hold time? | **60 minutes**, plus 5 minutes of unadvertised grace. | The docs ask for 60 minutes. Grace protects a customer who pays in the last seconds. | Phase 2 |
| B11 | How long do we keep personal data? | **API logs 90 days; passenger contact details 24 months after travel**, then anonymised. | A starting proposal. Check it against your tax, insurance and privacy obligations. | Go-live |

### Technical decisions

| # | Question | Recommendation | Why | Blocks |
|---|---|---|---|---|
| T1 | Stack | **Python 3.13, FastAPI, PostgreSQL 16, SQLAlchemy 2, Alembic.** One application and one background worker from the same codebase. No Redis, Celery or microservices. | PostgreSQL already provides the locking, the job queue and the audit store. | Phase 0 |
| T2 | Code generation from the GYG specs | **`datamodel-code-generator`** instead of the OpenAPI Generator named in the GYG skill. | It gives the same read-only generated contract without a Java or Docker build step. This departs from the skill, so it needs your agreement. If a trial in phase 0 fails, we use OpenAPI Generator. | Phase 0 |
| T3 | Hosting | Sandbox: **two small Fly.io servers in Ashburn, Virginia, one of them the database**. Production: see the [proposal](production-plan.md). | Quickest, easiest and cheapest way to start. | Phase 6 |
| T4 | Domains | Sandbox: Fly.io's free HTTPS address. Production: `gyg.<your domain>`. | GYG needs public HTTPS URLs. | Phase 6 |
| T5 | Staff interface | **Command-line tools only until certification**, then a small staff web interface. | GYG does not test it, but operations will need it before volume grows. | None |
| T6 | Alerts | Error tracking plus an uptime check, sent to a named person. | GYG expects action and a reply on failed bookings within 48 hours. | Go-live |

**Integrator Portal:** registered as a **single supplier** system (confirmed 2026-12-28), which limits testing to the configurations you use.

**Product mapping table (B2):** to be filled in once the API is complete and can be tested.

### Product mapping table

The first row is a synthetic example.

| Your product | Proposed product ID | GYG option ID | Start times | Season | Seats | Categories (ages) | Min–max per booking | Cut-off |
|---|---|---|---|---|---|---|---|---|
| *TEST Lake shuttle* | `HT-TEST-LAKE` | none | 08:00, 13:00 | all year | 14 | ADULT 13+, CHILD 3–12, INFANT 0–2 | 1–10 | 2 h |
| | | | | | | | | |

---

## 2. Findings that shaped the design

**Alberta no longer changes its clocks.** `America/Edmonton` is now UTC−06:00 all year. The legal change took effect on 2026-06-18, and 2026-11-01 was the first autumn without a clock change ([Alberta government](https://www.alberta.ca/albertas-new-time-system), [IANA release 2026c](https://data.iana.org/time-zones/tzdb/NEWS)). Software with older timezone data will put winter departures at −07:00, one hour wrong. We therefore:

- pin the timezone data version and refuse to start if a January 2027 Edmonton date is not −06:00;
- store each departure's local date and time as the source of truth, so a future rule change can be recalculated;
- verify with GYG that its own systems use −06:00 in winter.

**Some error codes switch products off.** `INVALID_PRODUCT` deactivates the option automatically. So does `NO_AVAILABILITY` on a slot where our availability response shows enough seats. Availability and reservation must therefore use one shared calculation, and a paused product reports 0 seats rather than `INVALID_PRODUCT`.

**A retry can look like an amendment.** Both reuse the same GYG booking reference. If our confirmation is lost after the hold expires, GYG reserves again and then books again. Unchanged details mean a retry (return the original booking). Changed details mean an amendment (create a new booking; GYG then cancels the old one). See [section 5](#5-reservation-engine-rules).

**Shared vehicles need extra notifications.** GYG says not to notify it about decreases caused by its own bookings. However, GYG does not know that two of our products share a bus. If a GYG booking on product A fills the bus, we must notify GYG that product B is sold out.

**GYG cancels at the moment of expiry.** Cancelling an already expired hold must succeed, not return an error.

**Formatting traps.** Activity times use the local offset (`-06:00`), but `reservationExpiration` must end in `+00:00`, not `Z`. Errors, including authentication failures, return HTTP 200. Unknown extra fields must be accepted. URLs must work with and without a trailing slash, with no redirect.

### Where GYG's sources disagree

| Topic | Conflict | Our choice |
|---|---|---|
| Hold time | The reserve page says at least 1 hour; the spec says at least 15 minutes and recommends 60 | 60 minutes |
| Bad category | The partner FAQ says `INVALID_CATEGORY`; the spec says `INVALID_TICKET_CATEGORY` | Follow the spec |
| Unknown product on `book` | The overview allows `INVALID_PRODUCT` everywhere; the `book` spec omits it | `VALIDATION_FAILURE` |
| `book` request | The schema requires `currency`, `retailPrice` and `comment`; three of GYG's own examples omit one or more | Accept requests without them, and ignore senseless prices |
| Notification sandbox | The change log mentions one; the spec lists only production | `https://supplier-api.getyourguide.com/sandbox` answers (401 without credentials, while made-up paths give 404). The portal does not show it |

---

## 3. Architecture

```
GetYourGuide ──HTTPS + Basic Auth──▶ channels/gyg ──┐
Viator (later) ────────────────────▶ channels/viator ├─▶ engine ──▶ PostgreSQL
Website (later) ───────────────────▶ channels/web ──┘                  │
                                                                       │
GetYourGuide ◀── availability notifications ── worker ◀── outbox table ┘
```

```
src/horizon/
  engine/        products, inventory, reservations, bookings. No GYG concepts.
  channels/gyg/  routes, auth, error mapping, notification client
    generated/   read-only models generated from the GYG specs
  worker.py      expires holds, sends notifications, applies retention
  cli.py         staff commands: load departures, seats, block, find a booking
  setup_file.py  reads products and schedules from a file
  retention.py   deletes old logs, anonymises old bookings
  config.py, db.py, audit.py, clock.py
openapi/         committed copies of the GYG specs
migrations/  tests/  docs/
```

- **Dependency rule:** channels call the engine; the engine never imports a channel. An automated test enforces this.
- **The engine speaks its own language:** it raises errors such as `NotEnoughSeats`. Each channel translates them into its partner's codes.
- **Adding Viator** means a new channel folder and mapping rows, with no change to inventory rules. Viator's API has not been reviewed yet, so this is a design goal, not a verified fit.

---

## 4. Database

| Table | Purpose | Key points |
|---|---|---|
| `channels` | GYG, Viator, website, phone | |
| `products` | What is sold | Timezone, party size limits, cut-off, status |
| `product_categories` | Categories each product accepts | Age range, needs an adult |
| `channel_products` | Product ID per channel | Unique per channel and external ID; pause per channel |
| `vehicles` | The fleet | Physical seats |
| `vehicle_runs` | **The shared seat inventory** | `seats_sellable`, start and end time |
| `vehicle_assignments` | Which vehicles serve a run | The database rejects overlapping use of a vehicle; a run can have a second bus |
| `departures` | One product at one time | Points to one run; several products can share it. Local date, local time and calculated UTC time. |
| `reservations` | Holds | Status, seats, expiry, channel reference, details fingerprint |
| `reservation_items` | Category and count | |
| `bookings` | Confirmed sales | Status, seats, contact details, comment, currency |
| `passengers` | One row per person | Category, name if known, retail price, unique ticket code, redeemed time |
| `notification_outbox` | Departures a channel must be told about | At most one pending row per channel and departure |
| `audit_events` | Who changed what, before and after | Append-only |
| `api_exchanges` | Partner requests and responses | Redacted, time-limited |

**Constraints that prevent duplicates even if application code is wrong:**

- one booking per reservation;
- one *confirmed* booking per channel, channel reference and details fingerprint;
- one *active* hold per channel, channel reference and details fingerprint;
- unique booking references and ticket codes;
- checks for positive counts and valid statuses.

The *fingerprint* is a hash of product, departure and sorted category counts.

**Status flow**

- Reservation: `held` → `booked`, `cancelled` or `expired`
- Booking: `confirmed` → `cancelled`

---

## 5. Reservation engine rules

**Raising and lowering seats.** The limit belongs to the vehicle run, so products sharing the bus change together. It cannot go below seats already sold or held, or above the seats of the assigned vehicles. Setting it to exactly the seats taken stops further sales. Every change needs a name and a reason, and is audited.

**Seats available** = `seats_sellable` − active held seats − confirmed seats, across *all* products on the run. It is calculated from the rows each time. There is no stored counter to drift.

**Changing inventory** always follows the same steps in one transaction:

1. Lock the vehicle run row.
2. Mark that run's overdue holds as expired.
3. Recalculate the available seats.
4. Write the reservation or booking, the audit event and any outbox row.
5. Commit.

The lock makes simultaneous requests for one bus queue up, while other buses are unaffected. Each transaction locks only one run, which avoids deadlocks between runs. A departure that is blocked, past or beyond its cut-off reports 0 seats.

**Expiry** does not depend on the worker: an overdue hold stops counting once its grace period ends. The worker tidies the status and triggers notifications.

**Duplicate and amendment handling**

| Situation | Result |
|---|---|
| Same `reserve` repeated while the hold is active | Return the same hold |
| Same reference, changed details | New hold, separate from the original |
| Same `book` repeated for one reservation | Return the original confirmation, even after the hold expired |
| Reserve and book again, same details, booking already confirmed | Return the original reservation, then the original booking. No extra seats used. |
| `book` on an expired hold, never confirmed | `INVALID_RESERVATION`; GYG reserves again and retries |
| Same `book` repeated with different contact, hotel, language or comment | Return the original confirmation and keep the newer details |
| `book` for another product, time or party than was reserved | Refuse; the hold stays valid |
| `book` after the cut-off but within the hold | Accept, as GYG requires |

**Known limitation:** GYG's amendment flow holds the new seats before releasing the old ones. On a full bus, even a reduction from 3 to 2 passengers can fail with `NO_AVAILABILITY`.

---

## 6. The six GYG functions

| Function | Behaviour | Errors besides the common ones* |
|---|---|---|
| `GET /1/get-availabilities/` | Every departure in the range, including those with 0 seats, plus cut-off. Empty list if none. Departures must exist 365 days ahead. | `INVALID_PRODUCT` |
| `POST /1/reserve/` | Checks product, categories, party size and seats, then holds for 60 minutes | `INVALID_PRODUCT`, `INVALID_TICKET_CATEGORY`, `INVALID_PARTICIPANTS_CONFIGURATION`, `NO_AVAILABILITY` |
| `POST /1/cancel-reservation/` | Releases the hold. Already cancelled or expired: success. Unknown or already booked: error. | `INVALID_RESERVATION` |
| `POST /1/book/` | Turns the hold into a booking with one ticket per person. Never fails because of price. | `INVALID_RESERVATION`, `INVALID_TICKET_CATEGORY`, `INVALID_PARTICIPANTS_CONFIGURATION` |
| `POST /1/cancel-booking/` | Cancels and frees the seats | `INVALID_BOOKING`, `BOOKING_ALREADY_CANCELED`, `BOOKING_IN_PAST`, `BOOKING_REDEEMED` |
| Notify availability (we call GYG) | See below | |

\* Common: `AUTHORIZATION_FAILURE`, `VALIDATION_FAILURE`, `INTERNAL_SYSTEM_FAILURE`, `RATE_LIMIT_EXCEEDED`. Add-ons are out of scope, so `INVALID_ADDONS_CONFIGURATION` is returned only if add-ons are sent.

`book` never returns `NO_AVAILABILITY`, although GYG allows it: a valid hold always has its seats, and an expired one is `INVALID_RESERVATION`, which makes GYG reserve again.

`INVALID_PARTICIPANTS_CONFIGURATION` is used only for real party size limits, never for low seats, because GYG copies the limits we return into the product's settings.

**When we notify GYG**

| Trigger | Source |
|---|---|
| Seats reach 0 | Sale on another channel or on another product sharing the run, a staff block, reduced capacity |
| Seats go from 0 to more than 0 | Cancellation, expired hold, unblocked departure, added capacity |
| Fewer than 7 seats, within 60 days | Only for products marked high demand; off by default |

New departures and paused products are announced as well. We skip decreases caused by GYG on the *same* product. The change and its outbox row are saved together, so none is lost. The worker reads current seats when sending, merges repeated changes, stays below 1,000 requests per 10 minutes and slows down on HTTP 429. It never sends scheduled full updates.

**Response targets (95th percentile):** reserve 3 s, book 4 s, cancel-reservation 2 s, cancel-booking 4 s, availability 3 s for one day and 10 s for 30 or more days. We aim for under 1 s on all of them. No request waits on an outside service.

---

## 7. Security, audit and privacy

- **Authentication:** Basic Auth over HTTPS, as GYG requires. Credentials are long and random, different per environment, compared in constant time and checked before the body is read. Two may be valid at once to allow rotation. After 30 failures in a minute, further wrong attempts get `RATE_LIMIT_EXCEEDED`; correct credentials always work, so nobody can lock GYG out.
- **Secrets:** held in the hosting provider's secret manager. The repository has only `.env.example` with empty values, and CI scans for secrets.
- **Database access:** the application's account cannot alter the schema, or update or delete audit events. Migrations use a separate account.
- **Audit:** every inventory, reservation, booking and staff change records actor, time, request ID and before/after values, in the same transaction as the change.
- **API log:** written separately, so failed requests are recorded too. Authorization headers are never stored; names, email, phone and comments are masked.
- **Personal data:** the comment field can contain dietary, medical or passport details, so it is never logged.

---

## 8. Environments

| | Sandbox | Production |
|---|---|---|
| Database, credentials, URL | Separate | Separate |
| Data | Synthetic only | Certification test product first, real products after approval |
| GYG notifications | Sandbox URL only | Off until you approve |
| Release | Automatic after tests pass | Manual approval, same build as sandbox |

- The database stores its environment name, and the application refuses to start if it does not match its configuration.
- The sandbox refuses to call GYG's production host.
- **GYG also runs tests against production.** Those use a clearly named test product on a test vehicle run, never a real departure.
- Backups are daily with point-in-time recovery, and a restore is rehearsed before go-live.

---

## 9. Testing

Tests use real PostgreSQL, not a substitute, and a controllable clock.

- **Contract:** every response is checked against GYG's spec, and GYG's examples are used as inputs. Every listed error code has a test, except `NO_AVAILABILITY` on `book` (see section 6).
- **Concurrency:** many simultaneous requests for the last seats, including across products sharing a bus, never oversell. The same `book` sent simultaneously creates one booking.
- **Flows:** lost confirmation and retry, re-reservation after expiry, amendment, cancellation at expiry.
- **Time:** −06:00 in summer and winter, correct expiry format, cut-off boundaries, outdated timezone data blocks startup.
- **Notifications:** each trigger, no message for the excluded cases, retry and rate limits, all against a fake GYG server.
- **Security:** bad credentials, no secrets or personal data in logs, audit events cannot be changed.
- **Text:** names in non-Latin scripts, very long comments.
- **Load:** a 365-day availability request and bursts of reservations.

---

## 10. Implementation plan

Each phase ends with passing tests and a review.

| Phase | Work | Done when |
|---|---|---|
| **0. Foundation** | Project setup, CI, committed specs, model generation, configuration, timezone check | A fresh checkout builds and passes; T2 is settled |
| **1. Engine** | Schema, inventory, holds, expiry, bookings, cancellation, audit | Concurrency and duplicate tests pass with no GYG code present |
| **2. GYG: availability and reservations** | Auth, response format, error mapping, availability, reserve, cancel-reservation | Contract tests pass for every error code |
| **3. GYG: bookings** | Book, cancel-booking, retries, amendments | All situations in section 5 pass |
| **4. Notifications and operations** | Worker, outbox, notification client, command-line tools, runbook | Every trigger passes against the fake server |
| **5. Sandbox** | Hosting, monitoring, Integrator Portal setup | GYG self-tests pass in the testing environment. **Done 2026-12-31:** 24 of 24 for June 2027; January 2027 also reported as passed. GYG's test address accepted our notifications the same day, though it did not say whether it knows the test products |
| **6. Certification** | Production environment, production self-tests, notification tests, GYG's live test | GYG confirms the integration |
| **7. Go-live** | Connect one low-risk product, watch it, then connect the rest | You approve each product |

**Points that need your explicit go-ahead:**

1. Starting phase 0, after this document is approved.
2. Creating cloud resources, which cost money.
3. GYG's final test. Per its FAQ, its team uses *active* GYG options in that phase. We should offer a new, dedicated option and agree the dates first.
4. Connecting each real product.

**Part 2:** private and charter tours, sold through GYG as `GROUP` products. Each one takes a whole vehicle run.

**Also not in this release:** Viator, website booking, payments, staff web interface, time-period products, price over API, add-ons, redemption. The schema leaves room for them.

---

## 11. Questions for GYG

For supplier-api@getyourguide.com. Nothing has been sent.

1. Do your systems use UTC−06:00 all year for `America/Edmonton`, following the 2026 change? **Evidence that they may not:** on 2026-12-31 the portal's self-test for January 2027 asked for `2027-01-15T00:00:00-07:00`. If the sales side does the same, an 8:00 winter departure would be shown as 7:00. Must be settled before selling winter dates.
2. If a customer changes only traveler details, not date or passengers, do you send a new reserve and book? If so, how should we distinguish that from a retry? Treating it as a retry returns the original booking reference, which you might then cancel.
3. After a hold expires, is success the right response to `cancel-reservation`, or do you expect `INVALID_RESERVATION`?
4. Can the final live test use a new, unpublished option instead of one already on sale?
5. Does a single-supplier system that sells only fixed-time, individually priced products need any group or time-period tests?
6. After an amendment, could a delayed or manual retry for the *original* details still arrive? If we answer `INVALID_RESERVATION`, you may reserve and book it again, leaving the customer with two bookings. How can we recognise such a retry?
7. If the same `book` request arrives twice with different contact or pickup details, is the last one to arrive always the newest?

### Sources

- [Overview](https://integrator.getyourguide.com/documentation/overview), [supplier endpoints](https://integrator.getyourguide.com/documentation/supplier_endpoints), [GYG endpoints](https://integrator.getyourguide.com/documentation/gyg_endpoints), [index](https://integrator.getyourguide.com/llms.txt)
- [Partner FAQ](https://www.getyourguide.supply/connectivity/partners-faqs): test phases, single-supplier registration, option connection checks
- [Alberta's new time system](https://www.alberta.ca/albertas-new-time-system), [IANA timezone release notes](https://data.iana.org/time-zones/tzdb/NEWS)
