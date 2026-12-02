-- Logical deletion preserves wallet references, voucher usage and checkout idempotency.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
