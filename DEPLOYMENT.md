# Deploying the backend on Railway

For the pending staging release (migrations 0039 to 0041), go to the
[staging release checklist](#staging-release-checklist-migrations-0039-to-0041) below.

1. In Railway: **New Project → Deploy from GitHub repo → `SIgmanixtech/Spaces_backend`**, and pick the branch to deploy.
2. Railway installs `requirements.txt` with Python 3.11 (`.python-version`) and starts the app with the command in `railway.json` (Uvicorn on Railway's `$PORT`). The health check is `/api/v1/health`.
3. Add these **Variables** in the Railway service. Copy the values from your local `.env`; never commit them.

| Variable | Value |
|---|---|
| `APP_ENV` | `production` |
| `DATABASE_URL` | Supabase connection string (session pooler, port 5432) |
| `SUPABASE_URL` | `https://<project-ref>.supabase.co` |
| `SUPABASE_PUBLISHABLE_KEY` | Supabase publishable key |
| `SUPABASE_SECRET_KEY` | Supabase secret key (server only) |
| `SUPABASE_JWT_AUDIENCE` | Same as your local `.env` (normally `authenticated`) |
| `PROPERTY_STORAGE_BUCKET` | `property-files` |
| `STORAGE_BACKEND` | `supabase` |
| `BUSINESS_TIMEZONE` | `Asia/Kolkata` |
| `CORS_ALLOWED_ORIGINS` | The two Vercel URLs, comma-separated, e.g. `https://space-client-app.vercel.app,https://space-frontend.vercel.app` |

4. Open **Settings → Networking → Generate Domain**. The API base URL for both frontends is `https://<that-domain>/api/v1`.

## Database

The Supabase database is already at migration **0008** (head). This code needs no new migration, so the start command does **not** run migrations. When a future change adds one, run `alembic upgrade head` deliberately, after a backup.

## After the frontends are deployed

Put their exact Vercel URLs in `CORS_ALLOWED_ORIGINS` and redeploy. Wildcards are refused. Without this, browsers block every request from the apps.

## Staging release checklist (migrations 0039 to 0041)

The `testing` branch carries three migrations that are **not applied** to staging (Supabase TEST) or production. Each step below needs the owner's explicit approval. Production is a separate decision.

1. **Confirm the target.** Railway `grateful-reverence / staging / Spaces_backend` and Supabase TEST (`xxgcthceufneozxdeeeg`). Check the linked project before any command; production must not be the target.
2. **Back up TEST.** Use `pg_dump -Fc` into the private backups folder, then record the file name.
3. **Check where you start.** Run `alembic current`. It should report `0038`.
4. **Apply the migrations.** Run `alembic upgrade head` against TEST only. This applies:
   - **0039:** historical invoices (`origin`, original PDF).
   - **0040:** member access (5 tables, RLS, append-only access log, `WEBSITE` lead source).
   - **0041:**
     - Adds the agreement statuses `PARTIALLY_SIGNED` and `REJECTED`.
     - Creates `agreement_policy`, `billing_policies` and `reconciliation_exceptions`, all with RLS and all empty.
     - Changes no existing row.
5. **Set `ACCESS_SIGNING_KEY`** (32 or more random characters) on the Railway staging service. Without it, QR passes stay off.
6. **Deploy** the `testing` commit to Railway staging. Then check `/api/v1/health`.
7. **Promote the Vercel builds.** Promote the admin and client Preview builds of the same commits to the staging domains.
8. **Smoke test with TEST accounts.** Do not send email and do not issue any invoice.
   - Sign in to the admin.
   - Open Accounts → Billing Policy. It should show "No billing policy is approved".
   - Open Accounts → Exceptions.
   - Open an agreement dialog.
   - Sign in to the member app and check My Access.
9. **Record the exceptions.** Enter the reconciliation exceptions in Accounts → Exceptions (EX-01 to EX-12 in the 17 Dec report). Do not change any amount.
10. **Owner decisions after the release.**
    - Approve a billing policy (none is approved by the migration).
    - Set the agreement expiry period, or leave it unset.
    - Verify PETRONAS, then link it to THE 27.

**Rollback.** `alembic downgrade 0040` refuses while any agreement is partially signed or rejected. `downgrade 0039` refuses while website leads exist. Otherwise, restore the backup from step 2.
