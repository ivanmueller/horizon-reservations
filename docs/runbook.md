# Runbook

Commands run as `uv run horizon ...`. Each prints the environment it acted on; check it. Dates and times are local. Every change needs `--by`, most need `--reason`, and all are audited.

## Everyday tasks

| Task | Command |
|---|---|
| See seats | `horizon departures HT-TEST-LAKE 2027-01-15 2027-01-20` |
| Find a booking, by our or GYG's reference | `horizon booking GYG189H3K1` |
| Raise or lower seats | `horizon seats HT-TEST-LAKE 2027-01-15 08:00 --lower 4 --by dana --reason "..."` |
| Stop selling one departure | `horizon block HT-TEST-LAKE 2027-01-15 08:00 --by dana --reason "..."` |
| Sell it again | `horizon unblock ...` |
| Stop selling a product on one channel | `horizon pause HT-TEST-LAKE --channel getyourguide --by dana --reason "..."` |
| Sell it again | `horizon resume ...` |

- A seat limit belongs to the vehicle, so all products sharing it change. Blocking affects only one product.
- **Blocking and pausing never cancel existing bookings.** Contact those customers and cancel through GYG.
- To stop selling, pause or block. **Never delete a product or change its GYG ID**: GYG would switch the option off.

## Adding products and departures

Edit a setup file (example: `setup/synthetic.toml`), then:

```bash
uv run horizon load setup/synthetic.toml --by dana
```

- `cutoff_minutes` must be at least 65, so that no hold outlasts the departure.
- A departure added to an existing trip must fit in the time its vehicle is scheduled for. Otherwise give it a schedule of its own.
- Loading twice is safe. It adds what is missing and never changes existing departures or their seats.
- Without `last_day`, departures are created 365 days ahead, the range GYG asks for. **Load the file again at least monthly** to keep that range full.
- Keep files with real products out of the sandbox.

## The staff page

Open `/staff/` on the server's address. It does the everyday work of the command line: departures and passenger lists, seats, stopping sales, pausing products and finding bookings.

- **Accounts:** `owner` always exists once its password is set (`HORIZON_STAFF_PASSWORD`; changing that setting and releasing again resets it). Managers add everyone else under *People*. Viewers can look at everything, customers included, but change nothing.
- Logins last 12 hours. After 10 wrong passwords for a name, that name must wait 10 minutes; people already logged in are not affected.
- Every change needs a reason and is kept in the audit history under the person's name.
- **Cancelling a tour** stops its sales and lists the customers left on it. It does not tell or refund them. Cancel each booking at GYG; when GYG tells us, the customer leaves the list. We have not yet seen how GYG's Supplier Portal does this: check it during certification.

## The worker

The worker must always be running, one per environment. In the sandbox it runs inside the web server (`HORIZON_RUN_WORKER=true`); otherwise start `horizon worker`. A second one waits as a standby. Every 5 seconds it expires overdue holds and sends notifications; every hour it applies data retention. `/health/worker` answers `stopped`, `late` or `notifications refused` when something is wrong.

If it stops, no booking is lost and nothing is oversold. GYG just learns about changes later.

## Notifications to GYG

Two switches must both be on: the three `HORIZON_GYG_NOTIFY_...` settings, and:

```bash
uv run horizon notifications getyourguide on --by dana
```

Turning it on does not announce older changes; GYG picks those up when it next asks. `off` stops everything at once. Messages already waiting stay in the queue and are sent, with the current seats, if you turn it on again.

`horizon notifications getyourguide status --by dana` shows the latest messages with GYG's answers, and what is waiting:

| Shown | Meaning | Action |
|---|---|---|
| waiting | Normal for a few seconds | If it grows, check the worker |
| waiting (HTTP_429) | Too many requests; everything pauses for 10 minutes | None, unless it repeats |
| waiting (AUTHORIZATION_FAILURE or HTTP_401) | GYG refused our credentials | Correct them and restart the worker |
| refused (INVALID_PRODUCT) | The option is not connected or not active at GYG | Fix it in the Supplier Portal, then use `retry` |
| refused (VALIDATION_FAILURE) | GYG could not read the message | A bug: see `api_exchanges` |

## When GYG reports a problem

**A failed booking.** GYG expects a reply within 48 hours. Find what happened:

```sql
SELECT at, endpoint, error_code, response, request_id
FROM api_exchanges
WHERE request->'data'->>'gygBookingReference' = 'GYG189H3K1'
ORDER BY at;
```

For `INTERNAL_SYSTEM_FAILURE`, search the application log for the `request_id`. GYG retries every 10 minutes, up to 10 times, so a prompt fix usually confirms the booking.

**An option was deactivated.** The usual causes are `INVALID_PRODUCT` (the ID at GYG does not match ours) and `NO_AVAILABILITY` while we showed seats. Look for that error code in `api_exchanges`, fix the cause, then reactivate the option in the Supplier Portal.

## Changing the password GYG uses

1. Move the current values to `HORIZON_GYG_PREVIOUS_USERNAME` and `HORIZON_GYG_PREVIOUS_PASSWORD`.
2. Put the new values in `HORIZON_GYG_USERNAME` and `HORIZON_GYG_PASSWORD`, then restart. Both now work.
3. Enter the new values in the Integrator Portal.
4. When calls succeed, remove the previous values and restart.

## Data retention

- API log: deleted after 90 days.
- Names, contact details, hotel and comments: cleared 24 months after travel. **This cannot be undone.** Dates, seats and prices stay.
