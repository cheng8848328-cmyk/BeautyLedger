CREATE TABLE IF NOT EXISTS roles (
    role VARCHAR(16) PRIMARY KEY
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS stores (
    id VARCHAR(32) PRIMARY KEY,
    name VARCHAR(120) NOT NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS employees (
    id VARCHAR(32) PRIMARY KEY,
    name VARCHAR(120) NOT NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS users (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    username VARCHAR(48) NOT NULL UNIQUE,
    role VARCHAR(16) NOT NULL,
    employee_id VARCHAR(32) UNIQUE,
    password_salt BINARY(16) NOT NULL,
    password_hash BINARY(32) NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    FOREIGN KEY (role) REFERENCES roles(role),
    FOREIGN KEY (employee_id) REFERENCES employees(id),
    CHECK ((role = 'employee') = (employee_id IS NOT NULL))
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS store_memberships (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    user_id BIGINT UNSIGNED NOT NULL,
    store_id VARCHAR(32) NOT NULL,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    granted_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY membership_identity (id,user_id,store_id),
    KEY user_access (user_id,active,store_id),
    FOREIGN KEY (user_id) REFERENCES users(id),
    FOREIGN KEY (store_id) REFERENCES stores(id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS staff_sessions (
    token_hash BINARY(32) PRIMARY KEY,
    user_id BIGINT UNSIGNED NOT NULL,
    expires_at BIGINT UNSIGNED NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS login_limits (
    attempt_key BINARY(32) PRIMARY KEY,
    started_at BIGINT UNSIGNED NOT NULL,
    attempts SMALLINT UNSIGNED NOT NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS work_services (
    store_id VARCHAR(32) NOT NULL,
    id VARCHAR(32) NOT NULL,
    name VARCHAR(160) NOT NULL,
    list_price_cents INT UNSIGNED NOT NULL,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    PRIMARY KEY (store_id,id),
    FOREIGN KEY (store_id) REFERENCES stores(id),
    CHECK (list_price_cents <= 999999999)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS service_records (
    id CHAR(32) PRIMARY KEY,
    store_id VARCHAR(32) NOT NULL,
    membership_id BIGINT UNSIGNED NOT NULL,
    employee_id VARCHAR(32) NOT NULL,
    second_employee_id VARCHAR(32),
    business_date DATE NOT NULL,
    service_id VARCHAR(32) NOT NULL,
    service_name VARCHAR(160) NOT NULL,
    original_price_cents INT UNSIGNED NOT NULL,
    amount_cents INT UNSIGNED NOT NULL,
    discount_cents INT UNSIGNED,
    gift_reason VARCHAR(240),
    booking_reference VARCHAR(64),
    note VARCHAR(500),
    status VARCHAR(24) NOT NULL,
    revision INT UNSIGNED NOT NULL DEFAULT 1,
    created_by BIGINT UNSIGNED NOT NULL,
    updated_by BIGINT UNSIGNED NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    submitted_at DATETIME(6),
    KEY review_queue (store_id,business_date,status),
    FOREIGN KEY (membership_id,created_by,store_id) REFERENCES store_memberships(id,user_id,store_id),
    FOREIGN KEY (employee_id) REFERENCES employees(id),
    FOREIGN KEY (second_employee_id) REFERENCES employees(id),
    FOREIGN KEY (store_id,service_id) REFERENCES work_services(store_id,id),
    FOREIGN KEY (updated_by) REFERENCES users(id),
    CHECK (second_employee_id IS NULL OR second_employee_id <> employee_id),
    CHECK (amount_cents <= 999999999 AND (discount_cents IS NULL OR discount_cents <= 999999999)),
    CHECK ((status = 'draft' AND submitted_at IS NULL) OR (status = 'pending_review' AND submitted_at IS NOT NULL))
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS record_audit_logs (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    record_id CHAR(32),
    actor_id BIGINT UNSIGNED NOT NULL,
    role VARCHAR(16) NOT NULL,
    store_id VARCHAR(32) NOT NULL,
    operation VARCHAR(32) NOT NULL,
    old_values JSON,
    new_values JSON NOT NULL,
    reason VARCHAR(240) NOT NULL,
    occurred_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    FOREIGN KEY (record_id) REFERENCES service_records(id),
    FOREIGN KEY (actor_id) REFERENCES users(id),
    FOREIGN KEY (role) REFERENCES roles(role),
    FOREIGN KEY (store_id) REFERENCES stores(id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS record_requests (
    actor_id BIGINT UNSIGNED NOT NULL,
    request_key CHAR(32) NOT NULL,
    request_hash BINARY(32) NOT NULL,
    receipt JSON,
    PRIMARY KEY (actor_id,request_key),
    FOREIGN KEY (actor_id) REFERENCES users(id)
) ENGINE=InnoDB;
