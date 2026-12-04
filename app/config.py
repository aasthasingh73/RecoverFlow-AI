from typing import Literal

from pydantic import Field, PostgresDsn, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "RecoverFlow AI"
    # Compose overrides host/port while preserving the locally URL-encoded credentials.
    database_host: str | None = None
    database_port: int | None = Field(default=None, ge=1, le=65535)
    # Required: there is no fallback database or embedded credential.
    database_url: PostgresDsn

    @field_validator("database_url")
    @classmethod
    def require_psycopg_driver(cls, value: PostgresDsn) -> PostgresDsn:
        if value.scheme != "postgresql+psycopg":
            raise ValueError("DATABASE_URL must use the postgresql+psycopg:// driver")
        return value


    @model_validator(mode="after")
    def override_database_address(self):
        if self.database_host is not None or self.database_port is not None:
            from sqlalchemy.engine import make_url
            url = make_url(str(self.database_url))
            self.database_url = PostgresDsn(url.set(host=self.database_host or url.host,
                                                  port=self.database_port or url.port).render_as_string(hide_password=False))
        return self


class SimulatorSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="SIMULATOR_")

    auto_complete: bool = True
    completion_delay_seconds: float = Field(default=2, ge=0, le=31_536_000)


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="WORKER_")

    poll_seconds: float = Field(default=2, gt=0, le=3600)
    batch_size: int = Field(default=50, ge=1, le=1000)
    max_errors: int = Field(default=3, ge=1, le=10)
    retry_seconds: float = Field(default=2, gt=0, le=3600)
    max_backoff_seconds: float = Field(default=60, gt=0, le=3600)
    reinvestigation_grace_seconds: float = Field(default=900, ge=0, le=86400)


class AgentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    reinvestigation_mode: Literal["mock", "live"] = "mock"
