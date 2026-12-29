"""Settings, read only from environment variables (or a local .env file)."""

from enum import StrEnum
from functools import lru_cache

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    SANDBOX = "sandbox"
    PRODUCTION = "production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HORIZON_", env_file=".env", extra="ignore")

    # Neither has a default: a missing value must stop startup, not pick an environment.
    environment: Environment
    database_url: SecretStr


class GygSettings(BaseSettings):
    """The username and password GetYourGuide uses to call us."""

    model_config = SettingsConfigDict(env_prefix="HORIZON_GYG_", env_file=".env", extra="ignore")

    username: str = Field(min_length=8)
    password: SecretStr = Field(min_length=24)
    # The outgoing pair, accepted only while GetYourGuide switches to new credentials.
    previous_username: str | None = Field(default=None, min_length=8)
    previous_password: SecretStr | None = Field(default=None, min_length=24)

    @model_validator(mode="after")
    def _previous_is_complete(self) -> "GygSettings":
        if (self.previous_username is None) != (self.previous_password is None):
            raise ValueError("Set both previous_username and previous_password, or neither.")
        return self

    def credentials(self) -> list[tuple[str, str]]:
        pairs = [(self.username, self.password.get_secret_value())]
        if self.previous_username and self.previous_password:
            pairs.append((self.previous_username, self.previous_password.get_secret_value()))
        return pairs


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment
