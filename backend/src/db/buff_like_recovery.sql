ALTER TABLE buff_like_jobs ADD COLUMN IF NOT EXISTS generation integer NOT NULL DEFAULT 0;
ALTER TABLE buff_like_jobs ADD COLUMN IF NOT EXISTS recovery_base integer NOT NULL DEFAULT 0;
ALTER TABLE buff_like_jobs ADD COLUMN IF NOT EXISTS recovery_reason text;
