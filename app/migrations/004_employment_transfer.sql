ALTER TABLE employment_assignments
    ADD COLUMN assignment_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT FIRST,
    DROP PRIMARY KEY,
    ADD PRIMARY KEY (assignment_id);

-- statement
ALTER TABLE service_records
    ADD COLUMN assignment_id BIGINT UNSIGNED DEFAULT NULL,
    ADD CONSTRAINT record_employment_assignment FOREIGN KEY (assignment_id)
        REFERENCES employment_assignments (assignment_id);
