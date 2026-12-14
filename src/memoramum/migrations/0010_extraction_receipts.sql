-- Episode receipts replace timestamp admission: transaction start times do
-- not order commit visibility. Writes, asks and these receipts commit as
-- one scope batch, so retry cannot duplicate a partially committed batch.
CREATE TABLE extraction_receipts (
    episode_id uuid PRIMARY KEY REFERENCES episodes(id),
    processed_at timestamptz NOT NULL DEFAULT now(),
    extractor_version text NOT NULL
);

-- Preserve completed work from deployments using the previous watermark.
-- An episode still uncommitted during migration remains unprocessed when
-- it becomes visible, even if its recorded_at predates this watermark.
INSERT INTO extraction_receipts (episode_id, processed_at, extractor_version)
SELECT e.id, x.last_run_at, 'legacy-watermark'
FROM episodes e JOIN extraction_state x ON x.scope_id=e.scope_id
WHERE e.recorded_at <= x.processed_through;
