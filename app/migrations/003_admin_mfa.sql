ALTER TABLE staff_sessions ADD COLUMN mfa_generation BINARY(16) DEFAULT NULL;
-- statement
CREATE TABLE mfa_credentials (
    user_id BIGINT UNSIGNED PRIMARY KEY,
    generation BINARY(16) NOT NULL,
    secret_box VARBINARY(48) DEFAULT NULL,
    key_id VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    enrolled_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    last_step BIGINT UNSIGNED NOT NULL,
    revoked_at DATETIME(6) DEFAULT NULL,
    CONSTRAINT mfa_credential_user FOREIGN KEY (user_id) REFERENCES users(id),
    CONSTRAINT mfa_credential_state CHECK ((revoked_at IS NULL) = (secret_box IS NOT NULL))
) ENGINE=InnoDB;
-- statement
CREATE TABLE mfa_attempt_state (
    user_id BIGINT UNSIGNED PRIMARY KEY,
    consecutive_failures TINYINT UNSIGNED NOT NULL DEFAULT 0,
    cooldown_until BIGINT UNSIGNED NOT NULL DEFAULT 0,
    last_failure_at BIGINT UNSIGNED DEFAULT NULL,
    authenticator_locked BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    CONSTRAINT mfa_attempt_user FOREIGN KEY (user_id) REFERENCES users(id),
    CONSTRAINT mfa_attempt_policy CHECK (consecutive_failures <= 20
        AND authenticator_locked = (consecutive_failures = 20))
) ENGINE=InnoDB;
-- statement
CREATE TABLE mfa_bootstrap (
    id TINYINT UNSIGNED PRIMARY KEY CHECK (id=1),
    closed_at DATETIME(6) DEFAULT NULL
) ENGINE=InnoDB;
-- statement
CREATE TABLE mfa_enrollment_authorizations (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    target_user_id BIGINT UNSIGNED NOT NULL,
    purpose ENUM('initial_bind','reset_bind') NOT NULL,
    token_digest BINARY(32) NOT NULL UNIQUE,
    issuance_source ENUM('owner','bootstrap') NOT NULL,
    issued_by BIGINT UNSIGNED DEFAULT NULL,
    issued_at BIGINT UNSIGNED NOT NULL,
    expires_at BIGINT UNSIGNED NOT NULL,
    consumed_at DATETIME(6) DEFAULT NULL,
    revoked_at DATETIME(6) DEFAULT NULL,
    request_id CHAR(32) NOT NULL,
    KEY mfa_authorization_target (target_user_id,purpose,expires_at),
    KEY mfa_authorization_source (issuance_source,expires_at),
    CONSTRAINT mfa_authorization_subject FOREIGN KEY (target_user_id) REFERENCES users(id),
    CONSTRAINT mfa_authorization_issuer FOREIGN KEY (issued_by) REFERENCES users(id),
    CONSTRAINT mfa_authorization_lifetime CHECK (expires_at > issued_at),
    CONSTRAINT mfa_authorization_outcome CHECK (consumed_at IS NULL OR revoked_at IS NULL),
    CONSTRAINT mfa_authorization_source_policy CHECK (
        (issuance_source='owner' AND issued_by IS NOT NULL)
        OR (issuance_source='bootstrap' AND issued_by IS NULL AND purpose='initial_bind'))
) ENGINE=InnoDB;
-- statement
CREATE TABLE mfa_challenges (
    token_hash BINARY(32) PRIMARY KEY,
    user_id BIGINT UNSIGNED NOT NULL,
    purpose ENUM('login','enroll','recover_replace','replace') NOT NULL,
    account_binding BINARY(32) NOT NULL,
    expected_generation BINARY(16) DEFAULT NULL,
    expires_at BIGINT UNSIGNED NOT NULL,
    attempts TINYINT UNSIGNED NOT NULL DEFAULT 0,
    new_generation BINARY(16) DEFAULT NULL,
    secret_box VARBINARY(48) DEFAULT NULL,
    key_id VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL,
    verified_step BIGINT UNSIGNED DEFAULT NULL,
    recovery_hashes JSON DEFAULT NULL,
    authorization_id BIGINT UNSIGNED DEFAULT NULL,
    replacement_proof ENUM('totp','recovery') DEFAULT NULL,
    UNIQUE KEY mfa_challenge_user_purpose (user_id,purpose),
    KEY mfa_challenges_user_expiry (user_id,expires_at),
    CONSTRAINT mfa_challenge_user FOREIGN KEY (user_id) REFERENCES users(id),
    CONSTRAINT mfa_challenge_authorization FOREIGN KEY (authorization_id) REFERENCES mfa_enrollment_authorizations(id),
    CONSTRAINT mfa_challenge_attempts CHECK (attempts < 5),
    CONSTRAINT mfa_challenge_purpose CHECK ((purpose='enroll') = (authorization_id IS NOT NULL)
        AND (purpose='replace') = (replacement_proof IS NOT NULL))
) ENGINE=InnoDB;
-- statement
CREATE TABLE mfa_recovery_codes (
    user_id BIGINT UNSIGNED NOT NULL,
    generation BINARY(16) NOT NULL,
    code_hash BINARY(32) NOT NULL,
    consumed_at DATETIME(6) DEFAULT NULL,
    PRIMARY KEY (user_id,generation,code_hash),
    CONSTRAINT mfa_recovery_user FOREIGN KEY (user_id) REFERENCES users(id)
) ENGINE=InnoDB;
-- statement
CREATE TABLE mfa_recovery_reservations (
    user_id BIGINT UNSIGNED NOT NULL,
    generation BINARY(16) NOT NULL,
    code_hash BINARY(32) NOT NULL,
    challenge_hash BINARY(32) NOT NULL UNIQUE,
    reserved_at BIGINT UNSIGNED NOT NULL,
    expires_at BIGINT UNSIGNED NOT NULL,
    PRIMARY KEY (user_id,generation,code_hash),
    CONSTRAINT mfa_reservation_code FOREIGN KEY (user_id,generation,code_hash)
        REFERENCES mfa_recovery_codes(user_id,generation,code_hash) ON DELETE CASCADE,
    CONSTRAINT mfa_reservation_challenge FOREIGN KEY (challenge_hash)
        REFERENCES mfa_challenges(token_hash) ON DELETE CASCADE,
    CONSTRAINT mfa_reservation_lifetime CHECK (expires_at > reserved_at)
) ENGINE=InnoDB;
-- statement
CREATE TABLE mfa_audit_logs (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    actor_id BIGINT UNSIGNED NOT NULL,
    target_id BIGINT UNSIGNED NOT NULL,
    operation VARCHAR(40) NOT NULL,
    reason VARCHAR(48) NOT NULL,
    request_id CHAR(32) NOT NULL,
    occurred_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT mfa_audit_actor FOREIGN KEY (actor_id) REFERENCES users(id),
    CONSTRAINT mfa_audit_target FOREIGN KEY (target_id) REFERENCES users(id)
) ENGINE=InnoDB;
