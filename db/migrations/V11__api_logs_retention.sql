-- V11: retention for raw `api_logs`.
--
-- Raw request logs are only needed until they have been aggregated into
-- `metrics` windows (1m/5m/1h); the windowing job only ever re-reads the last
-- two windows. At realistic traffic (a few thousand requests/min) the table
-- grows by millions of rows per day, so prune_api_logs deletes rows older than
-- `keep_hours`, in small batches so it never holds a long lock against the
-- collector's inserts. Called hourly by analytics-service
-- (PartitionMaintenanceJob). Aggregates in `metrics` are kept independently.

CREATE INDEX IF NOT EXISTS idx_api_logs_request_timestamp
    ON api_logs (request_timestamp);

CREATE OR REPLACE FUNCTION prune_api_logs(keep_hours INT DEFAULT 72, batch_size INT DEFAULT 20000)
RETURNS BIGINT
LANGUAGE plpgsql
AS $$
DECLARE
    cutoff  TIMESTAMPTZ := now() - make_interval(hours => keep_hours);
    deleted BIGINT := 0;
    n       BIGINT;
BEGIN
    -- 2h floor: the 1h window is aggregated at :02 for the previous hour.
    IF keep_hours < 2 THEN
        RAISE EXCEPTION 'keep_hours must be >= 2 (got %)', keep_hours;
    END IF;
    LOOP
        DELETE FROM api_logs
         WHERE id IN (SELECT id FROM api_logs
                       WHERE request_timestamp < cutoff
                       LIMIT batch_size);
        GET DIAGNOSTICS n = ROW_COUNT;
        deleted := deleted + n;
        EXIT WHEN n < batch_size;
    END LOOP;
    RETURN deleted;
END;
$$;
