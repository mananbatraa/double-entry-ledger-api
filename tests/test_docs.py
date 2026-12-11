"""README and ``.env.example`` stay in step with the code's settings and rules.

A setting that is missing from the docs, or documented with a stale default, is how an
operator ends up running with a value nobody chose.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import TypeAdapter

from ledger.config import Settings

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text()
ENV_EXAMPLE = (ROOT / ".env.example").read_text()
PREFIX = "LEDGER_"
FIELDS = Settings.model_fields

README_ROW = re.compile(r"^\| `(LEDGER_[A-Z0-9_]+)` \| `([^`]*)` \|", re.M)
ENV_LINE = re.compile(r"^(LEDGER_[A-Z0-9_]+)=(.*)$", re.M)


def env_name(field: str) -> str:
    return PREFIX + field.upper()


def parse(field: str, text: str) -> Any:
    """Read ``text`` the way pydantic-settings reads the environment variable."""
    return TypeAdapter(FIELDS[field].annotation).validate_python(text)


README_DEFAULTS = dict(README_ROW.findall(README))
ENV_DEFAULTS = dict(ENV_LINE.findall(ENV_EXAMPLE))


def test_readme_table_and_env_example_name_only_real_settings() -> None:
    known = {env_name(f) for f in FIELDS}
    assert set(README_DEFAULTS) - known == set(), "README documents unknown settings"
    assert set(ENV_DEFAULTS) - known == set(), ".env.example sets unknown settings"


@pytest.mark.parametrize("field", sorted(FIELDS))
def test_setting_documented_with_its_default(field: str) -> None:
    name = env_name(field)
    default = FIELDS[field].default
    assert name in README_DEFAULTS, f"{name}: no row in the README configuration table"
    assert parse(field, README_DEFAULTS[name]) == default, f"{name}: README default is stale"
    assert name in ENV_DEFAULTS, f"{name}: missing from .env.example"


@pytest.mark.parametrize("field", sorted(set(FIELDS) - {"database_url"}))
def test_env_example_uses_the_defaults(field: str) -> None:
    # The example's database URL points at the compose credentials on purpose.
    name = env_name(field)
    assert parse(field, ENV_DEFAULTS[name]) == FIELDS[field].default, name


def test_readme_alert_count_matches_rules() -> None:
    doc = yaml.safe_load((ROOT / "deploy/prometheus/rules/ledger.yml").read_text())
    n = sum(1 for g in doc["groups"] for r in g["rules"] if "alert" in r)
    assert f"{n} alert rules" in README
