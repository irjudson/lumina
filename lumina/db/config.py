"""Database configuration."""

from pathlib import Path
from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DRIVER_SCHEME = "postgresql+psycopg2://"


def normalize_postgres_url(url: str) -> str:
    """Name the psycopg2 driver in a PostgreSQL URL that names none.

    SQLAlchemy 2.1 maps a bare ``postgresql://`` to the psycopg (v3) driver,
    which lumina does not install; 2.0 mapped it to psycopg2.  Naming the
    driver keeps both on psycopg2.  A URL that already names a driver is kept.
    """
    for bare in ("postgresql://", "postgres://"):
        if url.startswith(bare):
            return DRIVER_SCHEME + url[len(bare) :]
    return url


class Settings(BaseSettings):
    # Database connection settings
    postgres_user: str = "pg"
    postgres_password: str = "buffalo-jump"
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "lumina"
    data_dir: str = "/app/data"
    sql_echo: bool = False
    # Whole URL from the environment (DATABASE_URL); overrides the parts above.
    database_url_env: Optional[str] = Field(default=None, alias="DATABASE_URL")

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        env_prefix="",
        extra="ignore",
        populate_by_name=True,
    )

    @property
    def database_url(self) -> str:
        """PostgreSQL URL with the psycopg2 driver named explicitly."""
        if self.database_url_env:
            return normalize_postgres_url(self.database_url_env)
        return (
            f"{DRIVER_SCHEME}{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def database_host_port(self) -> str:
        """Construct PostgreSQL host:port for direct connection."""
        return f"{self.postgres_host}:{self.postgres_port}"

    @property
    def faiss_index_dir(self) -> Path:
        """Get directory for FAISS index files."""
        return Path(self.data_dir) / "faiss_indices"


# Global settings instance
settings = Settings()
