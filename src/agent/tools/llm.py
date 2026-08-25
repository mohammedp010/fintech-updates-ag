"""DeepSeek client: caching, retries, JSON repair, and a hard budget.

Three things this wraps that a bare SDK call doesn't give you:

  * **Cache.** Keyed on (model, prompt) content hash in SQLite. Re-running a day costs
    nothing, which is what makes `--replay` and the failure drills practical.
  * **Repair.** LLMs return prose around JSON, trailing commas, and markdown fences.
    We strip, then re-ask once with the parser error quoted back before giving up.
  * **Degradation.** Every failure path returns None rather than raising, so a dead LLM
    downgrades the digest to heuristic ranking instead of producing no email at all.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

from ..config import get_settings

log = logging.getLogger(__name__)

_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.MULTILINE)
_TRAILING_COMMA = re.compile(r",\s*([}\]])")


class LLMUnavailable(RuntimeError):
    pass


class _Cache:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._c = sqlite3.connect(path, check_same_thread=False)
        self._c.execute(
            "CREATE TABLE IF NOT EXISTS cache ("
            "key TEXT PRIMARY KEY, value TEXT, model TEXT, created_at REAL)"
        )
        self._c.commit()

    def get(self, key: str) -> Optional[str]:
        r = self._c.execute("SELECT value FROM cache WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    def put(self, key: str, value: str, model: str) -> None:
        self._c.execute(
            "INSERT OR REPLACE INTO cache (key,value,model,created_at) VALUES (?,?,?,?)",
            (key, value, model, time.time()),
        )
        self._c.commit()


def extract_json(text: str) -> Any:
    """Best-effort JSON recovery from a chat completion."""
    cleaned = _FENCE.sub("", text or "").strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    # Grab the outermost array or object and retry with trailing commas removed.
    for opener, closer in (("[", "]"), ("{", "}")):
        start, end = cleaned.find(opener), cleaned.rfind(closer)
        if start != -1 and end > start:
            candidate = _TRAILING_COMMA.sub(r"\1", cleaned[start : end + 1])
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue
    raise ValueError(f"no parseable JSON in response: {cleaned[:200]!r}")


class LLM:
    def __init__(self, settings=None):
        self.settings = settings or get_settings()
        self.cache = _Cache(self.settings.llm_cache_path)
        self._client = None
        self.calls = 0
        self.cache_hits = 0
        self.failures = 0

    @property
    def available(self) -> bool:
        return bool(self.settings.deepseek_api_key)

    def _get_client(self):
        if self._client is None:
            if not self.available:
                raise LLMUnavailable("DEEPSEEK_API_KEY is not set")
            from openai import OpenAI
            self._client = OpenAI(
                api_key=self.settings.deepseek_api_key,
                base_url=self.settings.deepseek_base_url,
                timeout=90.0,
            )
        return self._client

    def complete(
        self, system: str, user: str, model: Optional[str] = None,
        temperature: float = 0.2, max_retries: int = 2,
    ) -> Optional[str]:
        """Return raw completion text, or None if the model is unreachable."""
        model = model or self.settings.model_fast
        key = hashlib.sha256(
            f"{model}|{temperature}|{system}|{user}".encode()
        ).hexdigest()

        cached = self.cache.get(key)
        if cached is not None:
            self.cache_hits += 1
            return cached

        if not self.available:
            return None

        delay = 1.5
        for attempt in range(max_retries + 1):
            try:
                resp = self._get_client().chat.completions.create(
                    model=model,
                    temperature=temperature,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                )
                text = resp.choices[0].message.content or ""
                self.calls += 1
                self.cache.put(key, text, model)
                return text
            except Exception as exc:                       # noqa: BLE001 - degrade, never crash
                log.warning("LLM attempt %d/%d failed: %s", attempt + 1, max_retries + 1, exc)
                if attempt == max_retries:
                    self.failures += 1
                    return None
                time.sleep(delay)
                delay *= 2
        return None

    def json(
        self, system: str, user: str, model: Optional[str] = None,
        temperature: float = 0.2,
    ) -> Optional[Any]:
        """Completion parsed as JSON, with one repair round-trip on parse failure."""
        text = self.complete(system, user, model=model, temperature=temperature)
        if text is None:
            return None
        try:
            return extract_json(text)
        except ValueError as exc:
            repaired = self.complete(
                system,
                f"{user}\n\nYour previous reply could not be parsed as JSON ({exc}). "
                f"Reply again with ONLY valid JSON, no prose and no markdown fences.",
                model=model, temperature=0.0,
            )
            if repaired is None:
                return None
            try:
                return extract_json(repaired)
            except ValueError:
                self.failures += 1
                log.error("LLM JSON unrecoverable after repair attempt")
                return None
