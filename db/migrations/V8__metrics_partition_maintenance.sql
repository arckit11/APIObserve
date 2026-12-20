-- V8: rolling monthly partitions for `metrics`.
--
-- V3 only created partitions for 2026-01..2026-03; every later row lands in
-- metrics_default, which defeats partition pruning. This function creates
-- monthly partitions from the oldest month present in the default partition
-- up to `months_ahead` months in the future, moving any existing rows out of
-- the default partition first (ATTACH fails if the default still holds rows
-- in the new range).
--
-- Idempotent: existing partitions are skipped. Called once here and daily by
-- analytics-service (PartitionMaintenanceJob).

CREATE OR REPLACE FUNCTION ensure_metrics_partitions(months_ahead INT DEFAULT 3)
RETURNS INT
LANGUAGE plpgsql
AS $$
DECLARE
    first_month DATE;
    last_month  DATE;
    m           DATE;
    m_end       DATE;
    part        TEXT;
    created     INT := 0;
BEGIN
    last_month := (date_trunc('month', now() AT TIME ZONE 'UTC')
                   + make_interval(months => months_ahead))::date;

    SELECT date_trunc('month', MIN(window_start) AT TIME ZONE 'UTC')::date
      INTO first_month
      FROM metrics_default;
    IF first_month IS NULL OR first_month > date_trunc('month', now() AT TIME ZONE 'UTC')::date THEN
        first_month := date_trunc('month', now() AT TIME ZONE 'UTC')::date;
    END IF;

    m := first_month;
    WHILE m <= last_month LOOP
        m_end := (m + INTERVAL '1 month')::date;
        part := format('metrics_%s', to_char(m, 'YYYY_MM'));

        IF to_regclass(part) IS NULL THEN
            EXECUTE format(
                'CREATE TABLE %I (LIKE metrics INCLUDING DEFAULTS INCLUDING CONSTRAINTS)', part);
            EXECUTE format(
                'INSERT INTO %I SELECT * FROM metrics_default
                  WHERE window_start >= %L::timestamptz AND window_start < %L::timestamptz',
                part, m || ' 00:00:00+00', m_end || ' 00:00:00+00');
            EXECUTE format(
                'DELETE FROM metrics_default
                  WHERE window_start >= %L::timestamptz AND window_start < %L::timestamptz',
                m || ' 00:00:00+00', m_end || ' 00:00:00+00');
            EXECUTE format(
                'ALTER TABLE metrics ATTACH PARTITION %I
                   FOR VALUES FROM (%L) TO (%L)',
                part, m || ' 00:00:00+00', m_end || ' 00:00:00+00');
            created := created + 1;
        END IF;

        m := m_end;
    END LOOP;

    RETURN created;
END;
$$;

SELECT ensure_metrics_partitions(3);
