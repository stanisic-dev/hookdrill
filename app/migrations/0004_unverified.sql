-- A check that could not see everything is neither passed nor failed.
ALTER TABLE simulations DROP CONSTRAINT simulations_status_check;
ALTER TABLE simulations ADD CONSTRAINT simulations_status_check
    CHECK (status IN ('running', 'passed', 'unverified', 'failed', 'error'));
