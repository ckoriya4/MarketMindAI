
-- =========================================================
-- MARKETMIND AI
-- TELEGRAM OTP AUTHENTICATION MIGRATION
-- PostgreSQL / Render
-- =========================================================

BEGIN;

-- =========================================================
-- 1. UPDATE USERS TABLE
-- =========================================================

ALTER TABLE mm_users
    ALTER COLUMN email DROP NOT NULL;

ALTER TABLE mm_users
    ADD COLUMN IF NOT EXISTS telegram_verified
    BOOLEAN NOT NULL DEFAULT FALSE;


-- =========================================================
-- 2. PENDING REGISTRATIONS TABLE
-- =========================================================

CREATE TABLE IF NOT EXISTS mm_pending_registrations (
    id BIGSERIAL PRIMARY KEY,

    full_name VARCHAR(100) NOT NULL,
    phone VARCHAR(20) NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,

    telegram_chat_id VARCHAR(64),

    start_token_hash VARCHAR(128) UNIQUE,
    start_token_expires_at TIMESTAMPTZ,

    otp_hash TEXT,
    otp_salt VARCHAR(64),
    otp_expires_at TIMESTAMPTZ,
    otp_attempts INTEGER NOT NULL DEFAULT 0,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    expires_at TIMESTAMPTZ NOT NULL
        DEFAULT (NOW() + INTERVAL '24 hours')
);


-- Add missing columns if an earlier version of this
-- migration has already created the table.

ALTER TABLE mm_pending_registrations
    ADD COLUMN IF NOT EXISTS telegram_chat_id VARCHAR(64);

ALTER TABLE mm_pending_registrations
    ADD COLUMN IF NOT EXISTS start_token_hash VARCHAR(128);

ALTER TABLE mm_pending_registrations
    ADD COLUMN IF NOT EXISTS start_token_expires_at TIMESTAMPTZ;

ALTER TABLE mm_pending_registrations
    ADD COLUMN IF NOT EXISTS otp_hash TEXT;

ALTER TABLE mm_pending_registrations
    ADD COLUMN IF NOT EXISTS otp_salt VARCHAR(64);

ALTER TABLE mm_pending_registrations
    ADD COLUMN IF NOT EXISTS otp_expires_at TIMESTAMPTZ;

ALTER TABLE mm_pending_registrations
    ADD COLUMN IF NOT EXISTS otp_attempts INTEGER NOT NULL DEFAULT 0;

ALTER TABLE mm_pending_registrations
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

ALTER TABLE mm_pending_registrations
    ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ
    NOT NULL DEFAULT (NOW() + INTERVAL '24 hours');


-- =========================================================
-- 3. PENDING REGISTRATION INDEXES
-- =========================================================

CREATE INDEX IF NOT EXISTS idx_mm_pending_registrations_phone
    ON mm_pending_registrations(phone);

CREATE INDEX IF NOT EXISTS idx_mm_pending_registrations_expiry
    ON mm_pending_registrations(expires_at);

CREATE INDEX IF NOT EXISTS idx_mm_pending_registrations_otp_expiry
    ON mm_pending_registrations(otp_expires_at);

CREATE INDEX IF NOT EXISTS idx_mm_pending_registrations_chat_id
    ON mm_pending_registrations(telegram_chat_id);


-- =========================================================
-- 4. VERIFIED USER TELEGRAM MAPPING
-- =========================================================

CREATE TABLE IF NOT EXISTS mm_user_telegram (
    id BIGSERIAL PRIMARY KEY,

    user_id BIGINT NOT NULL UNIQUE
        REFERENCES mm_users(id) ON DELETE CASCADE,

    chat_id VARCHAR(64) NOT NULL UNIQUE,

    linked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


CREATE INDEX IF NOT EXISTS idx_mm_user_telegram_chat
    ON mm_user_telegram(chat_id);


-- =========================================================
-- 5. NOTIFICATION CHANNEL SUPPORT
-- =========================================================

ALTER TABLE mm_notification_deliveries
    DROP CONSTRAINT IF EXISTS mm_notification_deliveries_channel_check;

ALTER TABLE mm_notification_deliveries
    ADD CONSTRAINT mm_notification_deliveries_channel_check
    CHECK (
        channel IN (
            'email',
            'sms',
            'whatsapp',
            'telegram'
        )
    );


-- =========================================================
-- 6. TELEGRAM DELIVERY INDEX
-- =========================================================

CREATE INDEX IF NOT EXISTS idx_mm_telegram_delivery_pending
    ON mm_notification_deliveries(status, next_attempt_at)
    WHERE channel = 'telegram';


-- =========================================================
-- 7. VERIFICATION
-- =========================================================

SELECT
    table_name
FROM information_schema.tables
WHERE table_schema = 'public'
AND table_name IN (
    'mm_pending_registrations',
    'mm_user_telegram'
)
ORDER BY table_name;


SELECT
    column_name,
    data_type
FROM information_schema.columns
WHERE table_schema = 'public'
AND table_name = 'mm_users'
AND column_name = 'telegram_verified';


SELECT
    'mm_users' AS table_name,
    COUNT(*) AS total_records
FROM mm_users

UNION ALL

SELECT
    'mm_pending_registrations',
    COUNT(*)
FROM mm_pending_registrations

UNION ALL

SELECT
    'mm_user_telegram',
    COUNT(*)
FROM mm_user_telegram;

COMMIT;

-- =========================================================
-- MIGRATION COMPLETE
-- =========================================================
