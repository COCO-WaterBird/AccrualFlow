-- ===========================================================================
-- AccrualFlow - reminders for unanswered correction requests (D-4).
--
-- Owner decision 2026-11-27: a department that does not answer a correction
-- request is reminded automatically, every business day, at most three
-- times.  A correction is answered once the department sends a new
-- submission after it.
--
-- One row per reminder attempt.  A FAILED send is recorded too, but does
-- not use up a reminder number, so the next run tries again.
-- ===========================================================================

CREATE TABLE IF NOT EXISTS correction_reminders (
    reminder_id BIGSERIAL PRIMARY KEY,

    correction_id BIGINT NOT NULL
        REFERENCES correction_requests(correction_id),

    reporting_month DATE NOT NULL,
    legal_entity VARCHAR(50) NOT NULL,
    department_id VARCHAR(100) NOT NULL,

    -- 1, 2 or 3 for a reminder that went out (or was prepared in DRY_RUN);
    -- NULL for a failed send.
    reminder_number INTEGER
        CHECK (reminder_number IS NULL OR reminder_number >= 1),

    -- The business date the reminder stands for.  The next reminder is
    -- due one business day after it.
    reminder_date DATE NOT NULL,

    recipient VARCHAR(255),
    subject TEXT,
    body TEXT,
    draft_path TEXT,

    gmail_message_id TEXT,

    status VARCHAR(30) NOT NULL
        CHECK (status IN ('PREPARED', 'SENT', 'FAILED')),

    sent_at TIMESTAMPTZ,
    error_message TEXT,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT chk_correction_reminder_number CHECK (
        (status = 'FAILED') = (reminder_number IS NULL)
    )
);

-- A reminder number is used once per correction request.
CREATE UNIQUE INDEX IF NOT EXISTS uq_correction_reminder_number
ON correction_reminders (correction_id, reminder_number)
WHERE reminder_number IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_correction_reminders_month
ON correction_reminders (reporting_month, legal_entity, department_id);


-- The progress ledger gains the REMINDER stage.
ALTER TABLE cycle_stage_runs
    DROP CONSTRAINT IF EXISTS chk_cycle_stage_runs_stage;

ALTER TABLE cycle_stage_runs
    ADD CONSTRAINT chk_cycle_stage_runs_stage CHECK (
        stage::text = ANY (
            ARRAY[
                'ERP_IMPORT'::varchar,
                'FREEZE'::varchar,
                'DISPATCH'::varchar,
                'DISCOVER'::varchar,
                'PARSE'::varchar,
                'CORRECTION'::varchar,
                'REMINDER'::varchar,
                'STATUS'::varchar,
                'MASTER_EXCEL'::varchar,
                'DATA_READY'::varchar
            ]
        )
    );
