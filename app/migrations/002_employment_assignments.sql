CREATE TABLE employment_assignments (
    membership_id BIGINT UNSIGNED PRIMARY KEY,
    employee_id VARCHAR(32) NOT NULL,
    user_id BIGINT UNSIGNED NOT NULL,
    store_id VARCHAR(32) NOT NULL,
    confirmed_at DATETIME(6) NOT NULL,
    effective_from DATETIME(6) DEFAULT NULL,
    effective_to DATETIME(6) DEFAULT NULL,
    start_basis VARCHAR(16) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_cs NOT NULL,
    start_evidence_ref VARCHAR(160) DEFAULT NULL,
    approved_by BIGINT UNSIGNED NOT NULL,
    open_employee_id VARCHAR(32) GENERATED ALWAYS AS (IF(effective_to IS NULL, employee_id, NULL)) STORED,
    UNIQUE KEY one_open_primary (open_employee_id),
    UNIQUE KEY employee_assignment_start (employee_id,effective_from),
    CONSTRAINT assignment_employee FOREIGN KEY (employee_id) REFERENCES employees(id),
    CONSTRAINT assignment_membership FOREIGN KEY (membership_id,user_id,store_id)
        REFERENCES store_memberships(id,user_id,store_id),
    CONSTRAINT assignment_approval FOREIGN KEY (approved_by) REFERENCES users(id),
    CONSTRAINT assignment_start_basis CHECK (
        (start_basis = 'LEGACY_UNKNOWN' AND effective_from IS NULL)
        OR (start_basis = 'EVIDENCED' AND effective_from IS NOT NULL
            AND start_evidence_ref IS NOT NULL AND CHAR_LENGTH(TRIM(start_evidence_ref)) > 0)
        OR (start_basis = 'SYSTEM_CONFIRMED' AND effective_from IS NOT NULL)
    ),
    CONSTRAINT assignment_interval CHECK (
        effective_to IS NULL
        OR (start_basis = 'LEGACY_UNKNOWN' AND effective_to > confirmed_at)
        OR (effective_from IS NOT NULL AND effective_to > effective_from)
    )
) ENGINE=InnoDB;
