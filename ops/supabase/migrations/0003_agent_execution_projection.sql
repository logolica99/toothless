-- Phase 09.1 durable OpenCode identity and state projection.
-- Apply only after owner review; the trusted Mac remains execution authority.
BEGIN;

ALTER TABLE toothless_private.agent_runs ADD COLUMN IF NOT EXISTS session_id text;

ALTER TABLE toothless_private.agent_runs
  DROP CONSTRAINT IF EXISTS agent_runs_state_check;

ALTER TABLE toothless_private.agent_runs
  ADD CONSTRAINT agent_runs_state_check
  CHECK (state IN (
    'queued','dispatching','running','working','awaiting_approval','awaiting_input',
    'paused','cancelling','cancelled','completed','incomplete','failed','interrupted','uncertain'
  ));

CREATE INDEX IF NOT EXISTS runs_owner_conversation_active_idx
  ON toothless_private.agent_runs(owner_id, conversation_id, updated_at DESC)
  WHERE state IN ('queued','dispatching','running','working','awaiting_approval','awaiting_input','paused','cancelling','interrupted','uncertain');

COMMIT;
