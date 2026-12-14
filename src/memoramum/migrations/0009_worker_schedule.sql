-- Operational only. A successful pass advances its own schedule even across
-- restarts. A failed/interrupted pass stays due for retry (doc 07 §2).
CREATE TABLE worker_schedule (
    name             text PRIMARY KEY,
    last_success_at  timestamptz NOT NULL
);
