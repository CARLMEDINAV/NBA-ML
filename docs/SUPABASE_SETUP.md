# Supabase setup · NBA TOTALS

## 1. Create the schema

The project schema is already present. For a fresh environment, apply these migrations in order:
1. `supabase/migrations/001_initial_schema.sql`
2. `supabase/migrations/002_service_role_write_grants.sql`

Migration 002 grants only SELECT/INSERT/UPDATE to the trusted `service_role`; public `anon` and `authenticated` remain read-only. Both migrations are tracked in this repository.

Tables:
- `games`: NBA fixtures and final scores.
- `predictions`: immutable model prediction snapshots.
- `prediction_results`: settlement/evaluation of a prediction.
- `player_predictions`: PTS, REB, AST, 3PM and PRA snapshots.

RLS is enabled. The browser publishable key has read-only access. Do not add public INSERT, UPDATE or DELETE policies.

## 2. Environment variables

Configure these in Vercel → Project → Settings → Environment Variables:

- `SUPABASE_URL`: project URL.
- `SUPABASE_SECRET_KEY`: secret key (`sb_secret_...`) from Supabase → Settings → API Keys. Server-side only.

The publishable key (`sb_publishable_...`) is not sufficient for backend writes. Do not paste it into this variable. The FastAPI backend uses the secret key only on the server, never in `public/` or browser JavaScript. Never commit the secret key or send it in chat.

## 3. What is persisted

When `SUPABASE_SECRET_KEY` is configured, the API:
- Saves pre-game totals forecasts from `/api/upcoming` with model version, line, probability, margin and context metadata.
- Saves player projections from `/api/player-props` for PTS, REB, AST, 3PM and PRA when those values exist in the model output.
- Updates game scores/status and settles stored totals forecasts when `/api/results` receives final results.
- Avoids repeated snapshots for the same game/model/market/line within the same UTC day.

If the secret is missing, the API keeps serving predictions normally and persistence remains disabled. Check `/api/health`: `supabase_persistence` reports whether the server secret is configured.

Player-prop snapshots are stored, but automatic player-prop settlement is not yet implemented because the current results pipeline does not supply final player box scores.

## 4. Deployment

After adding the Vercel variables, redeploy the project. The schema is intentionally independent from the Ridge model and existing CSV artifacts.

## Data integrity

A prediction row represents a forecast captured at its actual generation time. Do not backfill current predictions from final scores and label them as pre-game forecasts. Historical backtests should retain their source and model version in `metadata`.
