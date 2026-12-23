-- NBA TOTALS · backend-only write permissions
-- RLS remains enabled; anon/authenticated stay read-only.
grant select, insert, update on table
  public.games,
  public.predictions,
  public.prediction_results,
  public.player_predictions
to service_role;

grant usage, select on all sequences in schema public to service_role;
