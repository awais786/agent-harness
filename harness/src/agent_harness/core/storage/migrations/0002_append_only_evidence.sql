-- Evidence is append-only (H-04, FR-11): events, policy decisions and verifications can be
-- added but never changed or removed, even by a process writing SQL directly.

CREATE TRIGGER events_no_update BEFORE UPDATE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;

CREATE TRIGGER events_no_delete BEFORE DELETE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;

CREATE TRIGGER policy_decisions_no_update BEFORE UPDATE ON policy_decisions
BEGIN
    SELECT RAISE(ABORT, 'policy_decisions are append-only');
END;

CREATE TRIGGER policy_decisions_no_delete BEFORE DELETE ON policy_decisions
BEGIN
    SELECT RAISE(ABORT, 'policy_decisions are append-only');
END;

CREATE TRIGGER verifications_no_update BEFORE UPDATE ON verifications
BEGIN
    SELECT RAISE(ABORT, 'verifications are append-only');
END;

CREATE TRIGGER verifications_no_delete BEFORE DELETE ON verifications
BEGIN
    SELECT RAISE(ABORT, 'verifications are append-only');
END;
