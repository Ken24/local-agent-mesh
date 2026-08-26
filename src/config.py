"""シークレット・環境固有値(.env)と調整パラメータ(config/default.yaml)の読み込み・検証。

両者は意図的に別の名前空間として保持する(settings.secrets vs settings.tunable)。
フラットにマージすると、シークレットでない値が誤って.envに紛れ込む/その逆が起きても
気づきにくくなるため(このプロジェクトの過去の実装で実際に一度起きたミス)。
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

_DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "default.yaml"


class ConfigError(RuntimeError):
    """設定の読み込み・検証に失敗した場合に送出する。"""


class Secrets(BaseSettings):
    """シークレット・環境固有値。.envから読み込む。"""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="forbid")

    lm_studio_base_url: AnyHttpUrl
    lm_studio_model: str
    anthropic_api_key: SecretStr
    serper_api_key: SecretStr
    langfuse_public_key: SecretStr
    langfuse_secret_key: SecretStr
    langfuse_host: AnyHttpUrl
    sqlite_db_path: Path

    # UI(Chainlit)のログイン認証。chainlit_auth_secretはChainlit自身が内部でセッション署名に
    # 使う値で、このコードから.get_secret_value()を呼ぶことはない。それでもここに宣言するのは、
    # Secretsがextra="forbid"のため、宣言しないと.env内の正規のキーが「未知の値」として
    # 起動時エラーになってしまうため(実際に一度この状態で検知した)。
    chainlit_auth_secret: SecretStr
    app_username: str
    app_password: SecretStr

    # ChainlitのスレッドDB(PostgreSQL、docker-compose.ymlで起動)接続情報。
    postgres_user: str
    postgres_password: SecretStr
    postgres_db: str
    postgres_host: str = "localhost"
    postgres_port: int = 5432

    @property
    def chainlit_database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.postgres_user}:"
            f"{self.postgres_password.get_secret_value()}@"
            f"{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )


class ClaudeModelsConfig(BaseModel):
    qa_model: str
    fallback_model: str


class CostGuardConfig(BaseModel):
    warn_threshold_usd: float = Field(gt=0)
    hard_limit_usd: float = Field(gt=0)
    period: Literal["daily", "monthly"]

    @model_validator(mode="after")
    def _warn_below_hard(self) -> CostGuardConfig:
        if self.warn_threshold_usd > self.hard_limit_usd:
            raise ValueError(
                "cost_guard.warn_threshold_usd must be <= cost_guard.hard_limit_usd "
                f"(got warn={self.warn_threshold_usd}, hard={self.hard_limit_usd})"
            )
        return self


class CacheConfig(BaseModel):
    ttl_hours: int = Field(gt=0)


class ManagerConfig(BaseModel):
    """Manager主導のマルチエージェント協調ループの上限(dev_plan.md 2.8節)。"""

    max_loops: int = Field(gt=0)


class TunableConfig(BaseModel):
    """コード変更なしに調整したいパラメータ。config/default.yamlから読み込む。"""

    model_config = ConfigDict(extra="forbid")

    claude: ClaudeModelsConfig
    cost_guard: CostGuardConfig
    cache: CacheConfig
    manager: ManagerConfig


class Settings(BaseModel):
    secrets: Secrets
    tunable: TunableConfig


def _load_tunable_config(config_path: Path) -> TunableConfig:
    if not config_path.is_file():
        raise ConfigError(f"config file not found: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"failed to parse {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"{config_path} must contain a top-level mapping, got {type(raw).__name__}")

    try:
        return TunableConfig.model_validate(raw)
    except Exception as exc:
        raise ConfigError(f"invalid config in {config_path}: {exc}") from exc


def _load_secrets() -> Secrets:
    try:
        return Secrets()  # type: ignore[call-arg]  # pydantic-settings resolves from .env
    except Exception as exc:
        raise ConfigError(f"invalid or missing secrets in .env: {exc}") from exc


@lru_cache(maxsize=1)
def get_settings(*, config_path: Path | None = None) -> Settings:
    """アプリ全体で使う設定を読み込み・検証して返す。結果はプロセス内でキャッシュされる。

    起動時(main.pyの先頭)で一度呼び、キー欠落や型不一致を即座にエラーにする。
    テストではconfig_pathを明示的に渡してdefault.yaml以外を読ませられる。
    """
    resolved_path = config_path or _DEFAULT_CONFIG_PATH
    secrets = _load_secrets()
    tunable = _load_tunable_config(resolved_path)
    return Settings(secrets=secrets, tunable=tunable)


def log_active_config(settings: Settings) -> None:
    """有効な設定をINFOログへ出力する。SecretStrの中身は絶対に出力しない。"""
    logger.info(
        "active config: lm_studio_model=%s lm_studio_base_url=%s "
        "claude_qa_model=%s claude_fallback_model=%s "
        "cost_guard(period=%s, warn=%.2f, hard=%.2f) cache_ttl_hours=%d "
        "manager_max_loops=%d sqlite_db_path=%s "
        "app_username=%s postgres(host=%s, port=%d, db=%s)",
        settings.secrets.lm_studio_model,
        settings.secrets.lm_studio_base_url,
        settings.tunable.claude.qa_model,
        settings.tunable.claude.fallback_model,
        settings.tunable.cost_guard.period,
        settings.tunable.cost_guard.warn_threshold_usd,
        settings.tunable.cost_guard.hard_limit_usd,
        settings.tunable.cache.ttl_hours,
        settings.tunable.manager.max_loops,
        settings.secrets.sqlite_db_path,
        settings.secrets.app_username,
        settings.secrets.postgres_host,
        settings.secrets.postgres_port,
        settings.secrets.postgres_db,
    )
