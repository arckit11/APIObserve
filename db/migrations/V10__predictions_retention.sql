-- V10: retention for `predictions`.
--
-- The Dashboard triggers several ML calls per service on every refresh and
-- each prediction is persisted (V9), so the table grows by thousands of rows
-- per hour. prune_predictions deletes rows older than `keep_days`, in
-- batches so a large backlog never holds a long lock. Called daily by
-- analytics-service (PartitionMaintenanceJob).

CREATE INDEX IF NOT EXISTS idx_predictions_generated_at
    ON predictions (generated_at);

CREATE OR REPLACE FUNCTION prune_predictions(keep_days INT DEFAULT 30, batch_size INT DEFAULT 10000)
RETURNS BIGINT
LANGUAGE plpgsql
AS $$
DECLARE
    cutoff  TIMESTAMPTZ := now() - make_interval(days => keep_days);
    deleted BIGINT := 0;
    n       BIGINT;
BEGIN
    IF keep_days < 1 THEN
        RAISE EXCEPTION 'keep_days must be >= 1 (got %)', keep_days;
    END IF;
    LOOP
        DELETE FROM predictions
         WHERE id IN (SELECT id FROM predictions
                       WHERE generated_at < cutoff
                       LIMIT batch_size);
        GET DIAGNOSTICS n = ROW_COUNT;
        deleted := deleted + n;
        EXIT WHEN n < batch_size;
    END LOOP;
    RETURN deleted;
END;
$$;
