"""Shared fixtures. Every test here runs offline -- no network, no LLM, no API key."""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tests.helpers import NOW  # noqa: E402


@pytest.fixture
def now() -> datetime:
    return NOW
