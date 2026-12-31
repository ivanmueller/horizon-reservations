# Sandbox: getting it online

Two small servers on Fly.io in Ashburn, Virginia: one for the application, one for its private database. GitHub installs and updates everything; you need only a browser.

**Cost: normally nothing.** Both servers and the disk use about $4.53 (US) a month, and Fly.io's Free plan includes $5 once a card is added. Above $5, Fly.io bills the *whole* month, without a cap, and emails a warning when $1 is left. So check before adding anything else to this account.

**Why not Canada:** Fly.io closes Toronto in 2027 and accepts no new apps there. That is fine for synthetic data. Decide where real customers' data is kept before going live.

## Setup

**1. Fly.io:** sign up at [fly.io](https://fly.io) and add a card. In the dashboard, open **Tokens** and create an **organization** token.

**2. GitHub:** in this repository, open *Settings → Secrets and variables → Actions* and add two repository secrets:

| Name | Value |
|---|---|
| `FLY_API_TOKEN` | The Fly.io token |
| `SANDBOX_GYG_PASSWORD` | A new random password: 24 or more letters and digits. Keep a copy for step 4 |

**3. Start it:** open *Actions → CI → Run workflow*. When it finishes, the summary shows the address, normally `https://horizon-tours-sandbox.fly.dev`.

**4. Integrator Portal:** enter that address, the username `gyg-horizon-sandbox` and the password from step 2. The test products are `HT-TEST-LAKE` and `HT-TEST-TWOLAKES`.

**5. Notifications, when you reach that test:** add the credentials from the bottom of the portal's *Testing Configuration* page as the secrets `SANDBOX_NOTIFY_USERNAME` and `SANDBOX_NOTIFY_PASSWORD`, then run the workflow again. Messages go to GetYourGuide's test address, `https://supplier-api.getyourguide.com/sandbox`; `SANDBOX_NOTIFY_URL` can replace it.

**6. Sync check:** each run ends by playing GetYourGuide against the sandbox: hold, book, change, sell out, cancel. The run's summary shows the seats after every step.

After this, every change that passes the tests goes online by itself.

## Optional settings

Under *Settings → Secrets and variables → Actions*:

| Name | Kind | Use |
|---|---|---|
| `SANDBOX_APP_NAME` | Variable | Another name, if `horizon-tours-sandbox` is taken |
| `SANDBOX_FLY_ORG` | Variable | A company account at Fly.io. The free allowance is only for personal ones |
| `SANDBOX_GYG_PREVIOUS_PASSWORD` | Secret | While changing GYG's password: the old one, still accepted |
| `SANDBOX_STAFF_PASSWORD` | Secret | Password of the staff page's main account, `owner`: 12 or more characters. Change it here to reset it |
| `SANDBOX_DATABASE_URL` | Secret | Use a Supabase database instead; see below |

## Good to know

- **Synthetic data only.** Never put real customers here.
- The database has no public address, and its password is made during setup and shown to nobody.
- The servers' logs are in the Fly.io dashboard under *Logs*.
- To remove everything, delete both apps in Fly.io: `horizon-tours-sandbox` and `horizon-tours-sandbox-db`.

## Using Supabase instead

Nothing in the application changes. Decide before the first run, because data is not moved between databases.

1. Create a new, separate project in **Canada (Central)**, with a generated password. Turn its **Data API** off; we do not use it.
2. Click **Connect**, choose **Direct connection**, and copy the address. Put the password in place of `[YOUR-PASSWORD]`.
3. Save it as the secret `SANDBOX_DATABASE_URL`.

The server connects only if the database proves it is Supabase's. A database elsewhere needs its own certificate in `certs/`.

## Left for later, before real bookings

- **A managed database with tested backups.** The sandbox database has only daily disk copies, kept for five days, and nobody maintains it.
- **Reliability:** single servers do not meet GYG's 99.8% uptime requirement.
- **Limited database account:** built and tested (`HORIZON_APP_DATABASE_PASSWORD`), but the sandbox uses one account to keep setup short. The audit history still refuses changes.
- **Alerts** when something stops. `/health` and `/health/worker` are ready for a monitoring service.
- **A way for staff to work** without a command line.
- **A narrower Fly.io token** for releases, now that the apps exist.

Sources: [Fly.io pricing](https://docs.fly.io/about/pricing), [private networking](https://docs.fly.io/networking/private-networking), [volumes](https://docs.fly.io/volumes/overview), [Supabase connections](https://supabase.com/docs/guides/database/connecting-to-postgres)
