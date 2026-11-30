
-- =========================================================
-- MARKETMIND AI
-- TELEGRAM OTP AUTHENTICATION MIGRATION
-- Run once against the existing PostgreSQL database.
-- =========================================================


-- =========================================================
-- 1. UPDATE USERS TABLE
-- =========================================================

-- Email is no longer required for new registrations.
ALTER TABLE mm_users
    ALTER COLUMN email DROP NOT NULL;

-- Telegram verification status.
ALTER TABLE mm_users
    ADD COLUMN IF NOT EXISTS telegram_verified BOOLEAN
    NOT NULL DEFAULT FALSE;


-- =========================================================
-- 2. TELEGRAM OTP PENDING REGISTRATIONS
-- =========================================================

CREATE TABLE IF NOT EXISTS mm_pending_registrations (
    id BIGSERIAL PRIMARY KEY,

    full_name VARCHAR(100) NOT NULL,

    phone VARCHAR(20) NOT NULL UNIQUE,

    password_hash TEXT NOT NULL,

    telegram_chat_id VARCHAR(64),

    start_token_hash VARCHAR(128) UNIQUE,

    otp_hash TEXT,

    otp_salt VARCHAR(64),

    otp_expires_at TIMESTAMPTZ,

    otp_attempts INTEGER NOT NULL DEFAULT 0,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_mm_pending_registrations_phone
    ON mm_pending_registrations(phone);

CREATE INDEX IF NOT EXISTS idx_mm_pending_registrations_expiry
    ON mm_pending_registrations(otp_expires_at);


-- =========================================================
-- 3. TELEGRAM USER CONNECTION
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
-- 4. EXISTING AUTH OTP TABLE
-- =========================================================

-- Keep the existing table for compatibility.
-- Telegram OTP will be stored in pending registrations.

-- No destructive changes to existing OTP records.


-- =========================================================
-- 5. SIGNAL NOTIFICATION CHANNEL
-- =========================================================

-- Allow Telegram as a signal delivery channel.
-- Preserve existing email, SMS and WhatsApp channels.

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
-- 7. DATABASE CHECK
-- =========================================================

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


-- =========================================================
-- MIGRATION COMPLETE
-- =========================================================
