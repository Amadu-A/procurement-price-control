# app/settings.py
"""Настройки проекта и обязательные секреты среды выполнения."""

from base64 import b64decode
from binascii import Error as DecodeError
from ipaddress import ip_address
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

_SECRET_NAMES = ("postgres_password", "rabbitmq_password", "operator_password", "session_secret")
_REJECTED = {"example", "password", "changeme", "placeholder", "guest", "secret", "test"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env.example", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )
    spec_vlm_url: str = "http://shared-vlm:8000/v1"
    spec_vlm_model: str = "shared-vlm"
    spec_embedding_url: str = "http://shared-embedding:8000/v1"
    spec_embedding_model: str = "shared-embedding"
    spec_qdrant_url: str = "http://procurement-qdrant:6333"
    spec_index_alias: str = "procurement_products_active"
    characteristic_index_alias: str = Field(
        "procurement_characteristics_active", pattern=r"^[a-z][a-z0-9_]{2,62}$"
    )
    characteristic_low: float = Field(0.75, ge=0, le=1)
    characteristic_high: float = Field(0.95, ge=0, le=1)
    characteristic_gap: float = Field(0.05, ge=0, le=1)
    characteristic_batch: int = Field(48, ge=4, le=128)
    characteristic_budget: float = Field(2, gt=0, le=10)
    characteristic_timeout: int = Field(45, ge=5, le=120)
    characteristic_auto: bool = False
    spec_vlm_batch: int = Field(default=10, ge=1, le=200)
    spec_vlm_tokens: int = Field(default=24576, ge=512, le=32768)
    catalog_vlm_batch: int = Field(default=100, ge=1, le=100)
    catalog_vlm_max_tokens: int = Field(default=32768, ge=1024, le=65536)
    catalog_vlm_timeout: int = Field(default=600, ge=30, le=1800)
    catalog_vlm_interval: int = Field(default=5, ge=1, le=120)
    spec_model_timeout: int = Field(default=180, ge=10, le=900)
    spec_embedding_batch: int = Field(default=32, ge=1, le=96)
    spec_top_k: int = Field(default=50, ge=1, le=100)
    spec_index_batch: int = Field(default=128, ge=1, le=512)
    spec_index_slice_seconds: int = Field(default=60, ge=10, le=300)
    spec_max_rows: int = Field(default=2000, ge=1, le=10000)
    spec_max_bytes: int = Field(default=8388608, ge=8192, le=33554432)
    spec_retention_hours: int = Field(default=168, ge=1, le=2160)
    spec_search_concurrency: int = Field(default=1, ge=1, le=4)
    moonshot_api_key: SecretStr = SecretStr("")
    kimi_search_mode: Literal["responses_lite", "search_basic"]
    kimi_reserve_input_tokens: int = Field(ge=4096, le=1048576)
    kimi_reserve_search_calls: int = Field(ge=1, le=16)
    kimi_basic_max_bytes: int = Field(ge=1024, le=16000000)
    kimi_basic_search_usd: float = Field(gt=0, le=10)
    kimi_model: str = Field(min_length=1, max_length=100)
    kimi_concurrency: int = Field(ge=1, le=4)
    kimi_timeout_seconds: int = Field(ge=3, le=180)
    kimi_max_output_tokens: int = Field(ge=256, le=16384)
    kimi_balance_ttl_seconds: int = Field(ge=60, le=3600)
    kimi_search_cache_hours: int = Field(ge=1, le=72)
    kimi_max_attempts: int = Field(ge=1, le=2000)
    kimi_max_cost_usd: float = Field(gt=0, le=1000)
    kimi_input_usd: float = Field(gt=0, le=1000)
    kimi_cached_usd: float = Field(gt=0, le=1000)
    kimi_output_usd: float = Field(gt=0, le=1000)
    kimi_search_usd: float = Field(gt=0, le=10)
    spec_web_region: str
    spec_web_pages: int = Field(ge=1, le=12)
    spec_web_per_domain: int = Field(ge=1, le=2)
    spec_web_price_hours: int = Field(ge=1, le=168)
    spec_web_timeout: int = Field(ge=3, le=45)
    spec_web_max_bytes: int = Field(ge=50000, le=8388608)
    spec_extracting_key: SecretStr = SecretStr("")
    spec_mapper_key: SecretStr = SecretStr("")
    app_env: str
    api_port: int
    http_bind_ip: str
    catalog_stats_interval_seconds: int = Field(ge=1, le=3600)
    catalog_choices_ttl: int = Field(ge=1, le=3600)
    http_host_port: str
    postgres_host: str
    postgres_port: int
    postgres_db: str
    postgres_user: str
    postgres_password: SecretStr
    rabbitmq_host: str
    rabbitmq_port: int
    rabbitmq_user: str
    rabbitmq_vhost: str
    rabbitmq_password: SecretStr
    operator_password: SecretStr
    session_secret: SecretStr
    supplier_credentials_key: SecretStr = SecretStr("")
    ldrf_openapi_token: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    ldrf_max_bytes: int = Field(default=32 * 1024**3, gt=0, le=32 * 1024**3)
    ldrf_read_timeout_seconds: int = Field(default=330, ge=300, le=330)
    vi_openapi_token: SecretStr = SecretStr("")
    vi_catalog_timeout_seconds: int = Field(default=7200, ge=900, le=21600)
    vi_openapi_rpm: int = Field(default=75, ge=1, le=75)
    vi_openapi_max_inflight: int = Field(default=1, ge=1, le=1)
    vi_openapi_interval_seconds: float = Field(default=0.8, ge=0.8, le=60)
    vi_products_page_size: int = Field(default=40, ge=1, le=40)
    vi_products_sync_enabled: bool = True
    session_https_only: bool
    app_public_origin: str
    onec_mapper_origin: str
    onec_api_key: SecretStr
    mapper_base_url: str
    mapper_api_key: SecretStr
    data_dir: Path
    bootstrap_santech: bool
    bootstrap_wait_seconds: int = Field(ge=0, le=300)
    santech_publication_url: str
    import_batch_size: int = Field(ge=1, le=2000)
    upload_max_bytes: int = Field(gt=0)
    upload_zip_max_bytes: int = Field(gt=0)
    upload_zip_max_ratio: int = Field(gt=0)
    upload_max_sheets: int = Field(gt=0)
    upload_max_rows: int = Field(gt=0)
    upload_max_cells: int = Field(gt=0)
    supplier_timezone: str
    petrovich_price_region: str = Field(min_length=1, max_length=100)
    petrovich_socket: Path
    http_timeout_seconds: int = Field(gt=0, le=120)
    supplier_browser_url: str
    price_pdf_max_pages: int = Field(ge=1, le=1000)
    price_doc_timeout_seconds: int = Field(ge=1, le=120)
    price_doc_max_text_bytes: int = Field(ge=1024, le=33554432)
    job_timeout_seconds: int = Field(ge=60)
    staging_retention_hours: int = Field(ge=1)

    @field_validator("supplier_timezone")
    @classmethod
    def timezone_exists(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("Укажите часовой пояс IANA для расписания поставщиков") from exc
        return value

    @model_validator(mode="after")
    def secrets_present(self) -> "Settings":
        if (
            self.characteristic_low >= self.characteristic_high
            or self.characteristic_index_alias
            in (self.spec_index_alias, self.spec_index_alias + "_sample")
        ):
            raise ValueError("Проверьте пороги и отдельное имя индекса характеристик")
        for name in _SECRET_NAMES:
            self.check_secret(name)
        if key := self.supplier_credentials_key.get_secret_value():
            try:
                valid = len(key) == 44 and len(b64decode(key, altchars=b"-_", validate=True)) == 32
            except (DecodeError, ValueError):
                valid = False
            if not valid or "+" in key or "/" in key:
                raise ValueError("SUPPLIER_CREDENTIALS_KEY должен быть ключом Fernet")
        if self.mapper_base_url:
            self.check_secret("mapper_api_key")
            mapper = urlsplit(self.mapper_base_url)
            if (
                mapper.scheme not in {"http", "https"}
                or not mapper.hostname
                or mapper.username
                or mapper.query
                or mapper.fragment
            ):
                raise ValueError("Укажите корректный MAPPER_BASE_URL")
        for name in ("app_public_origin", "onec_mapper_origin"):
            origin = getattr(self, name)
            if name == "app_public_origin" and not origin:
                continue
            parts = urlsplit(origin)
            if (
                parts.scheme not in {"http", "https"}
                or not parts.hostname
                or parts.username is not None
                or parts.port == 0
                or parts.query
                or parts.fragment
                or parts.path not in {"", "/"}
                or any(c.isspace() or c in '"\\?#' for c in origin)
            ):
                raise ValueError(
                    f"{name.upper()} должен содержать только схему, хост и необязательный порт"
                )
            setattr(self, name, origin.rstrip("/"))
        for name in ("spec_extracting_key", "spec_mapper_key"):
            if getattr(self, name).get_secret_value():
                self.check_secret(name)
        if self.vi_products_sync_enabled:
            if self.vi_openapi_token.get_secret_value():
                self.check_secret("vi_openapi_token")
            else:
                # На установке без корпоративной интеграции работаем без дополнения.
                self.vi_products_sync_enabled = False
        if self.onec_api_key.get_secret_value():
            self.check_secret("onec_api_key")
        if self.rabbitmq_vhost == "/" or self.rabbitmq_user.lower() in {
            "guest",
            "admin",
            "shared_admin",
            "shared-admin",
        }:
            raise ValueError("Для RabbitMQ обязательны отдельные vhost и пользователь проекта")
        return self

    def check_secret(self, name: str) -> None:
        value = getattr(self, name).get_secret_value()
        if value.strip().lower() in _REJECTED or len(value.strip()) < 16:
            raise ValueError(f"Переменная {name.upper()} должна содержать реальный секрет")

    @property
    def catalog_origin(self) -> str:
        """Адрес карточек для документов, которые открываются вне веб-интерфейса."""
        if self.app_public_origin:
            return self.app_public_origin
        address = ip_address(self.http_bind_ip.strip("[]"))
        if address.is_unspecified:
            raise ValueError(
                "Для ссылок на карточки при публикации на всех IP укажите APP_PUBLIC_ORIGIN"
            )
        host = f"[{address}]" if address.version == 6 else str(address)
        return f"http://{host}:{self.http_host_port or self.api_port}"

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+asyncpg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )
