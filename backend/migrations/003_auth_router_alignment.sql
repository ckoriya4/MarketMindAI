
-- =========================================================
-- MARKETMIND AI
-- AUTH ROUTER DATABASE ALIGNMENT
-- =========================================================

BEGIN;

-- Add the exact columns expected by backend/auth/router.py.

ALTER TABLE mm_pending_registrations
    ADD COLUMN IF NOT EXISTS token_hash VARCHAR(128);

ALTER TABLE mm_pending_registrations
    ADD COLUMN IF NOT EXISTS token_expires_at TIMESTAMPTZ;

-- Preserve existing pending tokens if the earlier
-- migration was already executed.
UPDATE mm_pending_registrations
SET
    token_hash = COALESCE(token_hash, start_token_hash),
    token_expires_at = COALESCE(
        token_expires_at,
        start_token_expires_at,
        expires_at
    )
WHERE token_hash IS NULL
   OR token_expires_at IS NULL;

-- Token hash must be unique.
CREATE UNIQUE INDEX IF NOT EXISTS
    idx_mm_pending_registrations_token_hash
ON mm_pending_registrations(token_hash)
WHERE token_hash IS NOT NULL;

-- Index for token expiration cleanup.
CREATE INDEX IF NOT EXISTS
    idx_mm_pending_registrations_token_expires
ON mm_pending_registrations(token_expires_at);

COMMIT;

-- Verify required router columns.
SELECT column_name, data_type
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name = 'mm_pending_registrations'
  AND column_name IN (
      'phone',
      'password_hash',
      'telegram_chat_id',
      'token_hash',
      'token_expires_at',
      'otp_hash',
      'otp_salt',
      'otp_expires_at',
      'otp_attempts'
  )
ORDER BY column_name;
