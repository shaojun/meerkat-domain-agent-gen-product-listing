"""Startup settings and administrator-managed assets."""

import json
import os
import re
import shutil
import tempfile
import tomllib
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def public_base(url: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        raise ValueError("需要不含路径或凭据的 HTTP(S) 地址")
    return url.rstrip("/")


DEEPSEEK_MODEL = "openai:deepseek-flash"
DEEPSEEK_ENDPOINT = "https://api.deepseek.com"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PRODUCT_AGENT_", env_file=".env", extra="ignore", populate_by_name=True
    )

    data_dir: Path = Path("data")
    api_host: str = "127.0.0.1"
    api_port: int = 8780
    public_url: str | None = None
    secure_cookie: bool = False
    customizations_token: SecretStr | None = Field(default=None, min_length=32)
    customizations_allow_unauthenticated: bool = False
    restart_unit: str | None = Field(
        default=None, max_length=255, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*\.service$"
    )
    sandbox_image: str = "product-agent-sandbox:local"
    sandbox_prefix: str = Field(default="product-agent", pattern=r"^[a-z0-9][a-z0-9-]{0,47}$")
    sandbox_idle_seconds: int = Field(default=600, ge=1)
    sandbox_retention_seconds: int = Field(default=259200, ge=0)
    sandbox_reap_interval_seconds: int = Field(default=30, ge=1)
    mineru_url: str | None = Field(default=None, validation_alias="MINERU_API_URL")
    mineru_api_key: SecretStr | None = Field(default=None, validation_alias="MINERU_API_KEY")
    mineru_tier: Literal["flash", "basic", "standard", "advanced"] = "basic"
    mineru_timeout_seconds: int = Field(default=300, ge=1)
    model: str = DEEPSEEK_MODEL
    model_base_url: str | None = None
    model_api_key: SecretStr | None = None
    model_api_key_env: str = "DEEPSEEK_API_KEY"
    a2a_url: str | None = None
    a2a_name: str = "product-listing-and-staff-training-agent"
    a2a_version: str = "0.1.0"
    a2a_tokens: dict[str, SecretStr] = Field(default_factory=dict)
    nacos_url: str | None = None
    nacos_namespace: str = "public"
    nacos_username: str | None = None
    nacos_password: SecretStr | None = None
    feishu_app_id: str | None = None
    feishu_app_secret: SecretStr | None = None
    feishu_tenant_key: str | None = None
    preprocessor_api_url: str | None = None
    preprocessor_api_key: SecretStr | None = Field(
        default=None, validation_alias="BRFP_API_KEY", min_length=1
    )
    preprocessor_timeout_seconds: int = Field(default=1800, ge=1)

    @field_validator(
        "public_url", "a2a_url", "nacos_url", "mineru_url", "preprocessor_api_url", mode="before"
    )
    @classmethod
    def validate_origin(cls, value):
        return public_base(value) if value else None

    @property
    def origin(self) -> str:
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(self.api_host, self.api_host)
        if ":" in host:
            host = f"[{host}]"
        return self.a2a_url or self.public_url or f"http://{host}:{self.api_port}"


class ModelConfig(BaseModel):
    model: str = Field(pattern=r"^(openai|anthropic):[^\s:]+$", max_length=256)
    base_url: str | None = Field(default=None, max_length=512)
    api_key: SecretStr = Field(min_length=1, max_length=4096)

    @property
    def effective_base_url(self) -> str | None:
        return self.base_url or (DEEPSEEK_ENDPOINT if self.model == DEEPSEEK_MODEL else None)

    @field_validator("base_url", mode="before")
    @classmethod
    def validate_url(cls, value):
        if not value:
            return None
        url = urlsplit(value)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("Base URL 必须为不含凭据、查询或片段的 HTTP(S) URL")
        return value.rstrip("/")


class ModelUpdate(ModelConfig):
    model_config = ConfigDict(extra="forbid")

    @field_validator("api_key")
    @classmethod
    def validate_key(cls, value: SecretStr) -> SecretStr:
        key = value.get_secret_value()
        if not key.isascii() or not key.isprintable() or " " in key or "${" in key:
            raise ValueError("API key must be a single token")
        return value


class MCPServer(BaseModel):
    url: str
    include_tools: list[str] = Field(min_length=1)
    headers_env: dict[str, str] = Field(default_factory=dict)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        url = urlsplit(value)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("MCP URL 必须为不含凭据、查询或片段的 HTTP(S) URL")
        return value

    @field_validator("headers_env")
    @classmethod
    def validate_env(cls, value: dict[str, str]) -> dict[str, str]:
        if any(not re.fullmatch(r"PRODUCT_AGENT_MCP_[A-Z0-9_]+", name) for name in value.values()):
            raise ValueError("headers_env 需要以 PRODUCT_AGENT_MCP_ 开头的环境变量名称")
        return value


def parse_mcp(text: str) -> dict[str, MCPServer]:
    data = tomllib.loads(text)
    if data.keys() - {"servers"} or not isinstance(data.get("servers", {}), dict):
        raise ValueError("请用 [servers.<name>] 声明 MCP 服务")
    servers = {}
    for name, fields in data.get("servers", {}).items():
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name)
            or not isinstance(fields, dict)
            or fields.keys() - {"url", "include_tools", "headers_env", "transport"}
            or fields.get("transport", "streamable_http") not in ("http", "streamable_http")
        ):
            raise ValueError("MCP 服务名称、字段或传输类型无效")
        servers[name] = MCPServer.model_validate(fields)
    return servers


def atomic_write(path: Path, content: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


class Assets:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.root = settings.data_dir / "config"
        defaults = Path(__file__).with_name("defaults")
        if not self.root.exists():
            shutil.copytree(defaults, self.root)
        self.skills = self.root / "skills"
        self.instructions = self.root / "instructions.md"
        self.mcp = self.root / "mcp.toml"
        self.model_path = self.root / "model.json"

    def model(self) -> ModelConfig | None:
        if self.model_path.exists():
            return ModelConfig.model_validate_json(self.model_path.read_bytes())
        from dotenv import dotenv_values

        env_name = self.settings.model_api_key_env
        key = (
            self.settings.model_api_key
            or os.getenv(env_name)
            or dotenv_values(".env").get(env_name)
        )
        if key:
            return ModelConfig(
                model=self.settings.model, base_url=self.settings.model_base_url, api_key=key
            )
        return None

    def save_model(self, value: ModelConfig) -> None:
        data = {
            "model": value.model,
            "base_url": value.base_url,
            "api_key": value.api_key.get_secret_value(),
        }
        atomic_write(self.model_path, json.dumps(data).encode())

    def revision(self) -> str:
        from hashlib import sha256

        digest = sha256()
        for path in sorted(self.root.rglob("*")):
            if path.is_file() and not any(
                p.startswith(".") for p in path.relative_to(self.root).parts
            ):
                digest.update(str(path.relative_to(self.root)).encode() + b"\0")
                digest.update(path.read_bytes())
        return digest.hexdigest()
