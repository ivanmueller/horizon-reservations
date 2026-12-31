# Production plan

**Status: proposal, waiting for approval. Nothing here has been bought or built.** Prices are in US dollars a month before tax, read on the providers' pages on 2026-12-31.

## Recommendation

Run production at **DigitalOcean in Toronto**, and keep the free sandbox at Fly.io.

- Start with **about $27 a month** while GetYourGuide (GYG) tests production.
- Go to **about $40 a month** just before the first real booking.
- Build the staff page and the sync check first, on the sandbox, where they cost nothing.

## Why DigitalOcean

| | DigitalOcean, Toronto | Fly.io + Supabase |
|---|---|---|
| Cost for real bookings | **about $40** | about $32, plus storage for backups we would have to build |
| Where customer data is kept | **Canada** | Application in the US; database in Canada |
| Restore the database to any moment | **Last 7 days, included** | $100 extra; otherwise once a day |
| Uptime promise: application | **99.95%** | None found |
| Uptime promise: database | 99.5%, or 99.95% with a standby | None below Supabase's Enterprise plan |
| Accounts to manage | **One** | Two |

With daily backups only, a failure could lose a day of bookings that GYG customers have already paid for. That matters more than the $8 difference.

The application itself does not change. The deployment does, and has to be written and tested.

## Cost by stage

| Stage | What runs | Monthly |
|---|---|---|
| **Now** | Sandbox at Fly.io, within its free $5 | $0 |
| **A. GYG tests production** | One application server ($12), database with 1 GB memory ($15) | **about $27** |
| **B. Real bookings** | Two application servers ($24), the same database ($15), monitoring ($1) | **about $40** |
| **C. If needed** | As B, with a larger database and an automatic standby (from $60) | **from about $85** |

Not included: tax, exchange rate, a domain name, GYG's commission. DigitalOcean can email you when spending passes a limit you choose. That is a warning, not a cap.

### The one compromise in stage B

GYG requires 99.8% uptime, which allows about 86 minutes offline a month. DigitalOcean promises only 99.5% for a database without a standby, about 3.6 hours. That is their minimum promise, not what normally happens, but the risk is yours. If the database is offline, GYG cannot sell and may switch a tour off; confirmed bookings stay safe. Stage C removes this risk for about $45 more. **Suggestion:** start with B and move to C when the sales justify it, or after the first real outage.

## Steps

**1. Build on the sandbox (free)**

- **Staff page** with a login: departures and passenger lists, raise or lower seats, stop and resume sales, and mark a tour as cancelled with a list of the customers affected.
- **Daily sync check:** compares GYG's bookings with ours and lists every difference. We found no way to fetch GYG's bookings by API, so this starts from an export of their Supplier Portal. We need one sample of that export.
- **Alerts** by email when the system stops, a booking fails or GYG refuses a message.

**2. Get GYG's answers**

- Send the questions in section 11 of the [plan](architecture-and-plan.md#11-questions-for-gyg). Name changes and late retries must be settled before real bookings; winter times before winter dates go on sale.

**3. Set up production (stage A starts)**

- Separate database, passwords and address. Releases happen only when you start them.
- The application gets a limited database account that cannot change the audit history.
- **Restore a backup for real**, and record how long it takes.
- Only a test product, on a test vehicle.

**4. GYG's production tests**

- Enter the production details in the Integrator Portal and pass the self-tests again.
- GYG's own live test, on an option you agree with them first.

**5. Go live (stage B starts)**

- Load your real tours, all paused.
- **Enter seats already sold** for future dates, on every channel. Otherwise we would sell them twice.
- Connect **one** low-risk tour and compare every booking by hand for the first week. Then connect the others one at a time, each with your approval.

**If something goes wrong:** pause the tour with one action, return to the previous version, or restore the database. While a tour is paused, you can return it to manual availability in GYG's Supplier Portal.

## What we need from you

| What | When |
|---|---|
| Approval of the provider and stages A and B | Before step 3 |
| Who may use the staff page, and what each may change | Step 1 |
| A sample export of bookings from GYG's Supplier Portal, with names removed | Step 1 |
| The email to GYG | Now; their answer may take the longest |
| At least one tour live on GYG | Before step 4 |
| For each tour: times, seasons, length, vehicle and seats, ages, largest group, when sales close (at least 65 minutes before), GYG option ID | Before step 5 |
| Seats already sold for future dates | Step 5 |
| The GitHub repository made private | Now |

## Still to verify

- What DigitalOcean does when a step before a release fails, and whether customers notice a release. Its documentation is not explicit; we test this in stage A.
- The 1 GB database allows 22 connections. Our servers open up to 10 each, so that must come down.
- Whether that database can get a standby later without moving. Its documentation mentions restrictions for some new accounts.
- **Privacy law.** We could not confirm Alberta's exact rules for customer data kept abroad. Toronto avoids most of the question for our own system, but GYG handles the same data itself. Have your privacy notice checked before going live.

## Sources

DigitalOcean: [application prices](https://docs.digitalocean.com/products/app-platform/details/pricing/), [database prices](https://docs.digitalocean.com/products/databases/postgresql/details/pricing/), [regions](https://docs.digitalocean.com/platform/regional-availability/), [application uptime](https://www.digitalocean.com/sla/app-platform), [database uptime](https://www.digitalocean.com/sla/databases), [monitoring](https://www.digitalocean.com/products/uptime-monitoring). Fly.io: [prices](https://docs.fly.io/about/pricing), [regions](https://docs.fly.io/reference/regions). Supabase: [prices](https://supabase.com/pricing), [backups](https://supabase.com/docs/guides/platform/backups).
