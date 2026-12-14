-- One successful model batch per scope. The digest covers immutable source
-- IDs and model configuration, never the source text or generated answer.
CREATE TABLE reflection_state (
    scope_id text PRIMARY KEY REFERENCES scopes(id),
    batch_digest bytea NOT NULL CHECK (octet_length(batch_digest) = 32),
    processed_at timestamptz NOT NULL DEFAULT now()
);

-- Match the retention predicate, excluding already minimized decisions.
DROP INDEX pending_actions_created_at_id_idx;
CREATE INDEX pending_actions_created_at_id_idx ON pending_actions (created_at, id)
    WHERE resolved_at IS NULL OR payload <> '{}'::jsonb OR note IS NOT NULL
       OR ask_prompt NOT IN ('[expired]', '[erased]', '[resolved]');
CREATE INDEX pending_reflection_by_scope ON pending_actions (source_scope_id)
    WHERE action='remember' AND resolved_at IS NULL;
