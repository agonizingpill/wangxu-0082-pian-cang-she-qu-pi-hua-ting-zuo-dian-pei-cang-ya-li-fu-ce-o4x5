-- Batch loan recommendations: a proposed one-hull-one-pad plan that is later
-- confirmed atomically. The batch code is the idempotency key for retries.
CREATE TABLE loan_batches (
    code text PRIMARY KEY,
    status text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','signed','rejected')),
    requested_hulls text[] NOT NULL,
    -- Snapshot of the recommended selections, including scoring margins at
    -- recommendation time, so the plan stays auditable even if data changes.
    selections jsonb NOT NULL,
    created_by text NOT NULL REFERENCES users(username),
    signed_by text REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now(),
    signed_at timestamptz,
    CHECK ((status='signed') = (signed_at IS NOT NULL)),
    CHECK ((status='signed') = (signed_by IS NOT NULL))
);
ALTER TABLE pad_loans ADD COLUMN batch text REFERENCES loan_batches(code);
CREATE INDEX pad_loans_batch ON pad_loans(batch);
