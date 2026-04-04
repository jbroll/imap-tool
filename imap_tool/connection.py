"""IMAP connection configuration from environment and CLI flags."""

import os
from dataclasses import dataclass, field


@dataclass
class ImapConfig:
    """IMAP connection configuration.

    Resolved from CLI flags, falling back to environment variables:
      IMAP_HOST, IMAP_PORT, IMAP_USERNAME, IMAP_PASSWORD, IMAP_SSL
    """

    host: str = ""
    port: int = 993
    username: str = ""
    password: str = field(default="", repr=False)
    use_ssl: bool = True
    timeout: int = 30

    @classmethod
    def from_env(cls, **overrides) -> "ImapConfig":
        """Build config from environment variables, with CLI overrides applied."""
        config = cls(
            host=os.environ.get("IMAP_HOST", ""),
            port=int(os.environ.get("IMAP_PORT", "993")),
            username=os.environ.get("IMAP_USERNAME", ""),
            password=os.environ.get("IMAP_PASSWORD", ""),
            use_ssl=os.environ.get("IMAP_SSL", "true").lower() not in ("false", "0", "no"),
        )
        for key, value in overrides.items():
            if value is not None and hasattr(config, key):
                setattr(config, key, value)
        return config

    def validate(self) -> None:
        """Raise ValueError if required fields are missing."""
        if not self.host:
            raise ValueError("IMAP host required (--host or IMAP_HOST)")
        if not self.username:
            raise ValueError("IMAP username required (--username or IMAP_USERNAME)")
        if not self.password:
            raise ValueError("IMAP password required (--password-file or IMAP_PASSWORD)")
