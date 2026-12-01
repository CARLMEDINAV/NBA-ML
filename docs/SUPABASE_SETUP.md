# Supabase setup · NBA TOTALS

## 1. Create the schema

Open Supabase → SQL Editor, paste and run:
`supabase/migrations/001_initial_schema.sql`.

Tables:
- `games`: NBA fixtures and final scores.
- `predictions`: immutable model prediction snapshots.
- `prediction_results`: settlement/evaluation of a prediction.
- `player_predictions`: PTS, REB, AST, 3PM and PRA snapshots.

RLS is enabled. The browser publishable key has read-only access. Do not add public INSERT, UPDATE or DELETE policies.

## 2. Environment variables

Configure these in Vercel → Project → Settings → Environment Variables:

- `SUPABASE_URL`: project URL.
- `SUPABASE_SECRET_KEY`: secret key from Supabase API Keys (server-side only).

The publishable key is intended for browser use, but the trusted FastAPI backend must use the secret key for writes. Never commit the secret key or send it in chat.

## 3. Deployment

After applying the SQL and adding the Vercel variables, redeploy the project. The schema is intentionally independent from the Ridge model and existing CSV artifacts.

## Data integrity

A prediction row represents a forecast captured at its actual generation time. Do not backfill current predictions from final scores and label them as pre-game forecasts. Historical backtests should retain their source and model version in `metadata`.
