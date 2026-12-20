-- V9: persistence for prediction events + refresh-token revocation.

-- ─── predictions: idempotent ingest from the `predictions` topic ──────
-- The metrics-collector consumes ML prediction events; Kafka delivers
-- at-least-once, so the event_id is the dedup key.
ALTER TABLE predictions ADD COLUMN IF NOT EXISTS event_id UUID;
CREATE UNIQUE INDEX IF NOT EXISTS idx_predictions_event_id
    ON predictions (event_id) WHERE event_id IS NOT NULL;

-- ─── refresh_tokens: rotation, reuse detection, logout ────────────────
-- One row per issued refresh token (keyed by its JWT `jti`). A refresh
-- revokes the presented token and records its replacement; presenting an
-- already-revoked token is treated as theft and revokes the whole family
-- for that user.
CREATE TABLE IF NOT EXISTS refresh_tokens (
    jti          UUID PRIMARY KEY,
    user_id      UUID        NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    issued_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at   TIMESTAMPTZ NOT NULL,
    revoked_at   TIMESTAMPTZ,
    replaced_by  UUID
);

CREATE INDEX IF NOT EXISTS idx_refresh_tokens_user_active
    ON refresh_tokens (user_id) WHERE revoked_at IS NULL;
