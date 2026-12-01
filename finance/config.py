"""Paths, .env handling, and rules loading shared by every entry point."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = Path(os.environ.get("FINANCE_ENV_FILE", BASE_DIR / ".env"))

_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def load_env(path: Path = ENV_PATH) -> None:
    """Load KEY=VALUE pairs from .env into os.environ (real env vars win)."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _ENV_LINE.match(line)
        if not m:
            continue
        key, value = m.group(1), m.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def set_env_value(key: str, value: str, path: Path = ENV_PATH) -> None:
    """Insert or replace KEY=value in .env, creating it with 0600 permissions."""
    lines = path.read_text().splitlines() if path.exists() else []
    out, replaced = [], False
    for line in lines:
        m = _ENV_LINE.match(line)
        if m and m.group(1) == key:
            out.append(f"{key}={value}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n")
    os.chmod(path, 0o600)
    os.environ[key] = value


def db_path() -> Path:
    p = Path(os.environ.get("FINANCE_DB", "finance.duckdb"))
    return p if p.is_absolute() else BASE_DIR / p


def rules_path() -> Path:
    p = Path(os.environ.get("FINANCE_RULES", "rules.yaml"))
    return p if p.is_absolute() else BASE_DIR / p


def llm_model() -> str:
    return os.environ.get("FINANCE_LLM_MODEL", "claude-haiku-4-5")


@dataclass(frozen=True)
class MerchantRule:
    pattern: re.Pattern
    merchant: str
    category: str | None
    spend_type: str | None
    kind: str | None


@dataclass(frozen=True)
class Rules:
    categories: tuple[str, ...]
    category_spend_type: dict[str, str]
    merchant_rules: tuple[MerchantRule, ...]
    payment_patterns: tuple[re.Pattern, ...]
    card_payment_patterns: tuple[re.Pattern, ...]
    transfer_patterns: tuple[re.Pattern, ...]
    income_patterns: tuple[re.Pattern, ...]
    credit_account_patterns: tuple[re.Pattern, ...]
    account_types: dict[str, str]
    convenience_buckets: dict[str, tuple[str, ...]]
    strip_prefixes: tuple[re.Pattern, ...] = field(default_factory=tuple)


def _rx(p: str) -> re.Pattern:
    return re.compile(p, re.IGNORECASE)


@lru_cache(maxsize=4)
def load_rules(path: str | None = None) -> Rules:
    raw = yaml.safe_load(Path(path or rules_path()).read_text()) or {}
    categories = tuple(raw.get("categories", {}).keys())
    rules = []
    for r in raw.get("merchants", []):
        rules.append(
            MerchantRule(
                pattern=_rx(r["pattern"]),
                merchant=r["merchant"],
                category=r.get("category"),
                spend_type=r.get("spend_type"),
                kind=r.get("kind"),
            )
        )
        if r.get("category") and r["category"] not in categories:
            raise ValueError(f"rules.yaml: merchant rule {r['merchant']!r} uses unknown category {r['category']!r}")
    kinds = raw.get("kind_patterns", {})
    return Rules(
        categories=categories,
        category_spend_type={k: (v or "Elastic") for k, v in raw.get("categories", {}).items()},
        merchant_rules=tuple(rules),
        payment_patterns=tuple(_rx(p) for p in kinds.get("payment", [])),
        card_payment_patterns=tuple(_rx(p) for p in kinds.get("card_payment", [])),
        transfer_patterns=tuple(_rx(p) for p in kinds.get("transfer", [])),
        income_patterns=tuple(_rx(p) for p in kinds.get("income", [])),
        credit_account_patterns=tuple(_rx(p) for p in raw.get("credit_account_patterns", [])),
        account_types={k.lower(): v for k, v in (raw.get("account_types") or {}).items()},
        convenience_buckets={k: tuple(v) for k, v in raw.get("convenience_buckets", {}).items()},
        strip_prefixes=tuple(_rx(p) for p in raw.get("strip_prefixes", [])),
    )
