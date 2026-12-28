-- 015_log_seq_order.sql -- the audit log is read in the order it was appended (D-114).
--
-- GET /api/projects/{id}/log ordered by `at`, the API server's wall-clock reading,
-- with seq only breaking ties. A clock that steps backward (NTP, a VM resume, WSL)
-- gave a newer entry an earlier `at`, so it sorted below older ones and could fall
-- out of the newest page. seq is the order of appending and never goes backward, so
-- the log is now ordered and paged by seq alone. `at` stays what it is: the time
-- the clock gave when the entry was written.
--
-- This serves `WHERE project_id = $1 AND seq < $2 ORDER BY seq DESC LIMIT n`.
-- project_log_project_at_idx (001) is left in place.

CREATE INDEX IF NOT EXISTS project_log_project_seq_idx
    ON project_log (project_id, seq DESC);
