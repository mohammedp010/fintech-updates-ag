"""Settings and config loading. Env for secrets, YAML for policy."""
from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"
SAMPLES_DIR = ROOT / "samples"
LEARNING_DIR = ROOT / "learning"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    # LLM -- DeepSeek via the OpenAI-compatible surface.
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    # NOTE: deepseek-chat / deepseek-reasoner were retired 2026-07-24. V4 IDs only.
    model_fast: str = "deepseek-v4-flash"
    model_deep: str = "deepseek-v4-pro"

    # Delivery
    recipient_email: str = ""
    sender_name: str = "FinTech Intelligence Agent"
    gmail_credentials_path: str = "credentials.json"
    gmail_token_path: str = "token.json"

    # SMTP fallback -- used only when the Gmail API path fails.
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""

    # Ops
    db_path: str = str(DATA_DIR / "agent.db")
    log_path: str = str(DATA_DIR / "runs.jsonl")
    llm_cache_path: str = str(DATA_DIR / "llm_cache.db")
    dry_run: bool = False
    max_concurrent_fetches: int = 8

    @property
    def llm_enabled(self) -> bool:
        return bool(self.deepseek_api_key)


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def _load_yaml(name: str) -> dict[str, Any]:
    with open(CONFIG_DIR / name, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


@functools.lru_cache(maxsize=1)
def load_policy() -> dict[str, Any]:
    return _load_yaml("policy.yaml")


@functools.lru_cache(maxsize=1)
def load_sources() -> dict[str, Any]:
    return _load_yaml("sources.yaml")


@functools.lru_cache(maxsize=1)
def load_watchlist() -> dict[str, Any]:
    return _load_yaml("watchlist.yaml")


class EntityMatcher:
    """Word-boundary alias matching over the watchlist.

    Built once and reused: 31 entities x several aliases each is ~90 regexes, and we run
    them over every headline in the run. Longest alias wins so "HDFC Bank" beats "HDFC".
    """

    def __init__(self, watchlist: dict[str, Any] | None = None):
        wl = watchlist or load_watchlist()
        self._patterns: list[tuple[re.Pattern[str], str, str]] = []
        for group in ("banks", "asset_managers", "institutions"):
            for ent in wl.get(group, []):
                name = ent["name"]
                for alias in sorted(ent.get("aliases", [name]), key=len, reverse=True):
                    self._patterns.append(
                        (re.compile(rf"\b{re.escape(alias)}\b", re.IGNORECASE), name, group)
                    )
        self.primary_names = [
            e["name"] for g in ("banks", "asset_managers") for e in wl.get(g, [])
        ]

    def match(self, text: str) -> list[str]:
        """Return watchlist entity names mentioned in `text`, de-duplicated, order-stable."""
        found: list[str] = []
        for pattern, name, _group in self._patterns:
            if name not in found and pattern.search(text):
                found.append(name)
        return found

    def is_institution_only(self, names: list[str]) -> bool:
        """True when the only match is a regulator -- e.g. an RBI circular naming no bank."""
        return bool(names) and not any(n in self.primary_names for n in names)


@functools.lru_cache(maxsize=1)
def get_matcher() -> EntityMatcher:
    return EntityMatcher()
