from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MediaPath = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]


class CameraModes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default_path: MediaPath
    quality_path: MediaPath
    max_readers: int = Field(default=4, ge=1, le=64)


class GatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DSC_LIVE_", extra="ignore")
    environment: Literal["production", "test"] = "production"
    api_url: str
    token_url: str
    client_id: str
    secret_file: Path
    oauth_origin: str
    staff_client_id: str
    browser_origin: str
    allowed_gateway_origins: list[str]
    state_dir: Path = Path("/var/lib/dsc/live")
    mediamtx_binary: Path = Path("/usr/local/bin/mediamtx")
    mediamtx_config: Path = Path("/etc/dsc/mediamtx.json")
    request_timeout: float = Field(default=5, gt=0, le=10)
    poll_seconds: int = Field(default=5, ge=1, le=10)
    max_peers: int = Field(default=32, ge=1, le=64)
    role: Literal["field"] = "field"
    camera_modes: dict[str, CameraModes] = Field(default_factory=dict, max_length=32)

    @model_validator(mode="after")
    def endpoints(self) -> "GatewaySettings":
        for value in [
            self.api_url,
            self.token_url,
            self.oauth_origin,
            self.browser_origin,
            *self.allowed_gateway_origins,
        ]:
            url = urlsplit(value)
            if (
                not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
                or not (
                    url.scheme == "https"
                    or self.environment == "test"
                    and url.scheme == "http"
                    and url.hostname == "127.0.0.1"
                )
            ):
                raise ValueError("live endpoints require HTTPS without credentials")
        for value in [self.oauth_origin, self.browser_origin, *self.allowed_gateway_origins]:
            if urlsplit(value).path not in {"", "/"}:
                raise ValueError("browser and OAuth origins must not contain paths")
        if not self.allowed_gateway_origins:
            raise ValueError("at least one approved gateway origin is required")
        paths = [
            path
            for modes in self.camera_modes.values()
            for path in (modes.default_path, modes.quality_path)
        ]
        if len(paths) != len(set(paths)):
            raise ValueError("camera mode paths must be distinct")
        return self

    def validate_media_modes(self, config: dict) -> None:
        for modes in self.camera_modes.values():
            paths = config.get("paths", {})
            sources = [
                urlsplit(paths.get(path, {}).get("source", ""))
                for path in (modes.default_path, modes.quality_path)
            ]
            default, quality = sources
            parent, _, channel = default.path.rpartition("/")
            # Hikvision 102 and 101 must belong to the same physical video channel.
            if (
                default.scheme not in {"rtsp", "rtsps"}
                or not default.hostname
                or (default.scheme, default.netloc) != (quality.scheme, quality.netloc)
                or parent.lower() != "/streaming/channels"
                or not channel.isascii()
                or not channel.isdigit()
                or len(channel) < 3
                or not channel.endswith("02")
                or quality.path != f"{parent}/{channel[:-2]}01"
                or any(source.query or source.fragment for source in sources)
            ):
                raise ValueError("camera modes require paired main and sub RTSP sources")
