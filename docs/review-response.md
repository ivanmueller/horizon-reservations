# Response to the independent review of 2026-12-29

The review covered `c4dceb8`. Each finding was reproduced with a test on the unchanged code before anything was fixed. Those tests are in `tests/test_review_findings.py`, named after the finding.

| Finding | Verdict | What changed |
|---|---|---|
| **P1-01** Vehicle in two places | Confirmed, fixed | A new departure must fit inside its vehicle's scheduled time, including the trip's length. The loader and the engine both refuse it. |
| **P1-02** Booked seats shown as free | Confirmed, fixed | Bookings, holds and the seat limit are read in one statement, for availability and notifications. |
| **P1-03** Contact-only change | Agreed, **open** | Needs GYG's answer (question 2). |
| **P1-04** Late retry after an amendment | Agreed the path exists, **open** | A late `book` alone is refused and takes no seats; a test now proves that. A fresh `reserve` with the same details cannot be told from a real amendment, so it needs GYG's answer (question 6). |
| **P1-05** Two workers exceed the limit | Confirmed, fixed | One worker holds its lock for as long as it runs. The other takes over only when it stops or loses its connection. |
| **P2-01** Migration before the environment check | Confirmed, fixed | The check now runs first, for releases and for plain `alembic` commands. It also refuses a database that holds something else's tables. |
| **P2-02** Notifications not reliably off | Confirmed, fixed | "Off" also stops what is waiting. Removing the GitHub secrets removes them from the server. A release no longer reverses "off". |
| **P2-03** Weak acknowledgement | Confirmed, fixed | Only HTTP 202 with a `data` object clears the queue. |
| **P2-04** Passwords and personal data in errors | Confirmed, fixed | Settings errors never show values. Odd categories and unknown field names are not logged. GYG still gets back the category it sent, as its spec asks. |
| **P2-05** Supabase's web API | Confirmed, fixed | Access is removed from future tables too, and the setup guide now says to switch the API off. |
| **P2-06** Booking after departure | Confirmed, fixed | Sales must close at least 65 minutes before departure: the hold plus its grace period. |
| **P2-07** Late retries change contact details | Partly fixed | Anonymised bookings stay anonymised. **Open:** an older retry can still replace a newer pickup, because GYG's request carries no time or version (question 7). |

While fixing P2-06 we found a second way to the same problem: repeating `reserve` during the grace period started a new hour, even after sales had closed. That is now refused.

**Hosting points**

- **Done:** configurable Fly.io account and app name, verified database certificate, 10-minute release limit, fewer database connections, password rotation, and a worker check that notices a stopped worker and refused messages.
- **Documented:** a narrower Fly.io token after the first release.
- **Still to measure:** how long the first release takes online.

**Where we differ**

- **P2-03:** the strict check follows the spec. If GYG's sandbox accepts with an empty body, messages will repeat, at most every 30 minutes each. We will see this in the first notification test and adjust.
- **P2-06:** a 65-minute minimum means no last-minute sales through GYG. A shorter cut-off would need a shorter hold.
