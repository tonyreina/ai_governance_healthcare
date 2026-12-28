-- 016_restore_point.sql -- where a restore left the database, so a re-applied purge
-- reaches only what the restored dump brought back (D-115, R-53).
--
-- `make restore` loads a dump, then `scripts/purge_ledger.py mark` records a restore
-- point: the highest revision of each project's incarnation and the highest audit-log
-- seq of each project, as the dump left them. Re-applying a purge touches only rows at
-- or below both the purge's reach (the ledger) and the latest restore point. A row
-- written after the restore is above the point, whatever its timestamp, even when the
-- restored sequence hands it a number the purge once covered. Matching on time instead
-- (D-55) failed whenever a clock stepped: purged rows with a later timestamp were
-- skipped, and new rows with an earlier one were destroyed.
--
-- Owner only: the API is granted nothing on either table (server/app/roles.py,
-- NO_ACCESS). `mark` runs this file itself before recording a point, because a dump
-- from before this migration brings no such tables, so it must stay idempotent.

CREATE TABLE IF NOT EXISTS restore_point (
    point     bigint PRIMARY KEY,
    -- Shown when a re-apply runs, so an operator can see which restore it is
    -- bounded by. Information only: nothing compares it with another clock.
    marked_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS restore_point_reach (
    point       bigint NOT NULL REFERENCES restore_point (point) ON DELETE CASCADE,
    project_id  text NOT NULL,
    -- A revision reach (incarnation and max_rev) or an audit-log reach (max_seq).
    incarnation uuid,
    max_rev     integer,
    max_seq     bigint,
    CONSTRAINT restore_point_reach_shape CHECK (
        (incarnation IS NOT NULL AND max_rev IS NOT NULL AND max_seq IS NULL)
        OR (incarnation IS NULL AND max_rev IS NULL AND max_seq IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS restore_point_reach_point_idx
    ON restore_point_reach (point, project_id);
