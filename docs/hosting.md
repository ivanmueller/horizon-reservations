# Sandbox: getting it online

One small server on Fly.io (Toronto) and a free Supabase database (Canada). GitHub installs and updates everything; you need only a browser.

**Cost: $0 to about $5 a month (US).** Supabase's free plan covers the database. The server costs about $4, which Fly.io's free allowance of $5 a month covers once a card is added.

## Setup

**1. Supabase:** create a new, separate project at [supabase.com](https://supabase.com/dashboard).

- Region: **Canada (Central)**. Let it generate the password, and copy it.
- Turn the **Data API** off if you are offered the choice; otherwise do it later in the project's settings. We do not use it.
- When the project is ready, click **Connect** at the top, choose **Direct connection**, and copy the address. Replace `[YOUR-PASSWORD]` with the password.

**2. Fly.io:** sign up at [fly.io](https://fly.io) and add a card. In the dashboard, open **Tokens** and create an **organization** token.

**3. GitHub:** in this repository, open *Settings → Secrets and variables → Actions* and add three repository secrets:

| Name | Value |
|---|---|
| `SANDBOX_DATABASE_URL` | The Supabase address, with its password |
| `FLY_API_TOKEN` | The Fly.io token |
| `SANDBOX_GYG_PASSWORD` | A new random password: 24 or more letters and digits. Keep a copy for step 5 |

**4. Start it:** open *Actions → CI → Run workflow*. When it finishes, the summary shows the address, normally `https://horizon-tours-sandbox.fly.dev`.

**5. Integrator Portal:** enter that address, the username `gyg-horizon-sandbox` and the password from step 3. The test products are `HT-TEST-LAKE` and `HT-TEST-TWOLAKES`.

**6. Notifications, when you reach that test:** add the values the portal shows as `SANDBOX_NOTIFY_URL`, `SANDBOX_NOTIFY_USERNAME` and `SANDBOX_NOTIFY_PASSWORD`, then run the workflow again.

After this, every change that passes the tests goes online by itself.

## Optional settings

Under *Settings → Secrets and variables → Actions*:

| Name | Kind | Use |
|---|---|---|
| `SANDBOX_APP_NAME` | Variable | Another name, if `horizon-tours-sandbox` is taken |
| `SANDBOX_FLY_ORG` | Variable | A company account at Fly.io. The free allowance is only for personal ones |
| `SANDBOX_GYG_PREVIOUS_PASSWORD` | Secret | While changing GYG's password: the old one, still accepted |

After the first release, you can replace `FLY_API_TOKEN` with a token for this app only, from the app's own **Tokens** page.

## Good to know

- **Synthetic data only.** Never put real customers here.
- Each release also removes the access Supabase's web API has to our tables.
- The server connects only to a database that proves it is Supabase's. A database elsewhere needs its own certificate in `certs/`.
- The server's log is in the Fly.io dashboard under *Logs*.
- To remove everything, delete the app in Fly.io and the project in Supabase.

## Left for later, before real bookings

- **Backups:** Supabase's free plan has none to restore from. Production needs them.
- **Reliability:** one server and a free database do not meet GYG's 99.8% uptime requirement.
- **Limited database account:** built and tested (`HORIZON_APP_DATABASE_PASSWORD`), but the sandbox uses one account to keep setup short. The audit history still refuses changes.
- **Alerts** when something stops. `/health` and `/health/worker` are ready for a monitoring service.
- **A way for staff to work** without a command line.

Sources: [Supabase pricing](https://supabase.com/pricing), [Supabase connections](https://supabase.com/docs/guides/database/connecting-to-postgres), [Fly.io pricing](https://docs.fly.io/about/pricing)
