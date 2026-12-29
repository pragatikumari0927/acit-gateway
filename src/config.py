"""ACIT Gateway configuration using Pydantic Settings."""

from functools import lru_cache
from typing import Self

from pydantic import AnyHttpUrl, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
        hide_input_in_errors=True,
        str_min_length=1,
    )

    # Razorpay test-mode credentials
    RAZORPAY_KEY_ID: str = Field(
        ..., pattern=r"^rzp_test_.+", description="Razorpay test key ID (rzp_test_*)"
    )
    RAZORPAY_KEY_SECRET: str = Field(..., description="Razorpay test key secret")
    RAZORPAY_WEBHOOK_SECRET: str = Field(..., description="Razorpay webhook secret")

    # API key for service-to-service auth
    API_KEY: str = Field(..., description="Service-to-service API key")
    AUDIT_ADMIN_API_KEY: str = Field(
        ...,
        description="Dedicated API key authorized for the audit:admin scope",
    )

    # Database
    DATABASE_URL: str = Field(
        default="sqlite:///./data/acit.db",
        description="SQLite or PostgreSQL database URL",
        repr=False,
    )

    # Chaos engineering
    CHAOS_ENABLED: bool = Field(default=False, description="Enable chaos injection")
    CHAOS_FAILURE_RATE: float = Field(
        default=0.05, ge=0.0, le=1.0, description="Chaos failure rate (0-1)"
    )

    # MCP integration
    MCP_ENABLED: bool = Field(default=False, description="Enable MCP server")

    # Empty values disable external telemetry, including in the offline CLIs.
    METRICS_TOKEN: str = Field(default="", min_length=0, repr=False)
    OTLP_TRACES_ENDPOINT: str = Field(default="", min_length=0)

    # Logging
    LOG_LEVEL: str = Field(default="INFO", description="Log level")

    @model_validator(mode="after")
    def distinct_credentials(self) -> Self:
        """Keep full Audit export separate from ordinary Merchant access."""
        if self.API_KEY == self.AUDIT_ADMIN_API_KEY:
            raise ValueError("API_KEY and AUDIT_ADMIN_API_KEY must differ")
        if self.METRICS_TOKEN:
            if (
                self.METRICS_TOKEN
                in {
                    self.API_KEY,
                    self.AUDIT_ADMIN_API_KEY,
                    self.RAZORPAY_KEY_SECRET,
                    self.RAZORPAY_WEBHOOK_SECRET,
                    self.RAZORPAY_KEY_ID,
                }
                or not self.METRICS_TOKEN.strip()
            ):
                raise ValueError("METRICS_TOKEN must be a separate scraper secret")
        if self.OTLP_TRACES_ENDPOINT:
            url = AnyHttpUrl(self.OTLP_TRACES_ENDPOINT)
            if url.username or url.password or url.query or url.fragment:
                raise ValueError("Use a collector URL without credentials, query or fragment")
        return self


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()  # type: ignore[call-arg]  # populated from the environment


# Module-level instance for convenience
settings = get_settings()
