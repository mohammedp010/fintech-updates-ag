"""Validation at the node boundaries. These are regression tests for bugs that shipped
silently -- each one produced a plausible-looking digest with wrong content."""
from __future__ import annotations

from agent.models import Category, Classification


def test_valid_enum_member_survives_coercion():
    """Regression, and the worst bug of the build: `class Category(str, Enum)` stringifies
    as "Category.REGULATORY", not "regulatory", so the before-validator's
    `Category(str(v).lower())` raised on a *valid* member and fell through to OTHER.
    Every internally-constructed Classification collapsed to `other` and nothing crashed."""
    c = Classification(relevant=True, category=Category.REGULATORY)
    assert c.category is Category.REGULATORY


def test_llm_string_category_is_coerced():
    assert Classification(relevant=True, category="  Enforcement ").category is Category.ENFORCEMENT


def test_unknown_category_degrades_instead_of_raising():
    """A model that invents a category must not kill the run."""
    assert Classification(relevant=True, category="corporate_vibes").category is Category.OTHER


def test_materiality_is_clamped_not_trusted():
    assert Classification(relevant=True, materiality=9).materiality == 5
    assert Classification(relevant=True, materiality=0).materiality == 1
    assert Classification(relevant=True, materiality="4").materiality == 4
    assert Classification(relevant=True, materiality=None).materiality == 1
