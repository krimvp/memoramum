-- Content-free evidence. Each scrub and its receipt commit together.
CREATE TABLE privacy_retention_receipts (
    object_kind text NOT NULL CHECK (object_kind IN ('episode','pending_action')),
    object_id uuid NOT NULL,
    run_id uuid NOT NULL,
    actor text NOT NULL CHECK (actor = 'system:retention'),
    policy_days integer NOT NULL CHECK (policy_days > 0),
    cutoff timestamptz NOT NULL,
    processed_at timestamptz NOT NULL,
    disposition text NOT NULL CHECK (
        (object_kind='episode' AND disposition='excerpt_removed')
        OR (object_kind='pending_action' AND disposition IN ('expired','copy_removed'))
    ),
    PRIMARY KEY (object_kind, object_id)
);
CREATE INDEX ON privacy_retention_receipts (run_id);
CREATE INDEX ON episodes (recorded_at, id) WHERE content IS NOT NULL;
CREATE INDEX ON pending_actions (created_at, id)
    WHERE payload <> '{}'::jsonb OR note IS NOT NULL OR ask_prompt NOT IN ('[expired]', '[erased]');
