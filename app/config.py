from dataclasses import dataclass, field
import os

MODE = "TEST_ONLY"


@dataclass(frozen=True)
class Settings:
    environment: str = "development"
    session_seconds: int = 3600
    test_password: str = field(repr=False, kw_only=True)

    def __post_init__(self) -> None:
        if self.environment not in {"development", "test"}:
            raise ValueError("BeautyLedger TEST_ONLY accepts only development or test")
        if self.session_seconds < 1:
            raise ValueError("session_seconds must be positive")
        if not self.test_password.strip():
            raise ValueError("Set BL1_TEST_PASSWORD to a non-empty TEST_ONLY password.")
        if not 1 <= len(self.test_password) <= 128:
            raise ValueError("The TEST_ONLY password must contain 1–128 characters")
        try:
            self.test_password.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("The TEST_ONLY password must be valid UTF-8") from None

    @classmethod
    def from_environ(cls) -> "Settings":
        environment = os.environ.get("BL1_ENV")
        if not environment or not environment.strip():
            raise ValueError("Set BL1_ENV to development or test before starting TEST_ONLY.")
        return cls(
            environment=environment,
            test_password=os.environ.get("BL1_TEST_PASSWORD", ""),
        )
