"""Settings, read only from environment variables (or a local .env file)."""

from enum import StrEnum
from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    SANDBOX = "sandbox"
    PRODUCTION = "production"

    @property
    def hosted(self) -> bool:
        return self in (Environment.SANDBOX, Environment.PRODUCTION)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HORIZON_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    # Neither has a default: a missing value must stop startup, not pick an environment.
    environment: Environment
    database_url: SecretStr
    # Do the background work inside the web server, so that one small server is enough.
    run_worker: bool = False

    @field_validator("database_url")
    @classmethod
    def _use_our_driver(cls, url: SecretStr) -> SecretStr:
        """Accept an address exactly as database providers show it."""
        scheme, separator, rest = url.get_secret_value().strip().partition("://")
        if scheme in ("postgres", "postgresql"):
            scheme = "postgresql+psycopg"
        return SecretStr(scheme + separator + rest)


class GygSettings(BaseSettings):
    """The username and password GetYourGuide uses to call us."""

    model_config = SettingsConfigDict(
        env_prefix="HORIZON_GYG_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )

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


GYG_PRODUCTION_HOST = "supplier-api.getyourguide.com"


class GygNotifySettings(BaseSettings):
    """How we call GetYourGuide. Without a URL, nothing is ever sent."""

    model_config = SettingsConfigDict(
        env_prefix="HORIZON_GYG_NOTIFY_",
        env_file=".env",
        extra="ignore",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    # Everything before /1/notify-availability-update, as shown in the Integrator Portal.
    url: str | None = None
    username: str | None = None
    password: SecretStr | None = None

    @model_validator(mode="after")
    def _complete(self) -> "GygNotifySettings":
        if len({self.url is None, self.username is None, self.password is None}) > 1:
            raise ValueError("Set the notify url, username and password together, or none.")
        return self

    def check_allowed(self, environment: Environment) -> None:
        """Only production may talk to GetYourGuide's production service."""
        if self.url is None:
            return
        address = urlsplit(self.url)
        if address.scheme != "https":
            raise ValueError("The notify URL must use https.")
        host = (address.hostname or "").rstrip(".").lower()
        sandbox = "sandbox" in address.path.lower().split("/")
        if (
            host == GYG_PRODUCTION_HOST
            and not sandbox
            and environment is not Environment.PRODUCTION
        ):
            raise ValueError(f"{environment.value} must not notify GetYourGuide's production.")


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment
