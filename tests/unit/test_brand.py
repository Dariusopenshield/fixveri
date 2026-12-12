"""Directive 03: customer-facing text follows brand.json; internal identifiers are left untouched."""

from __future__ import annotations

import ast
import re
import secrets
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest

from app import brand
from app.agent.chat import HELP
from app.agent.main import AGENT_DESCRIPTION
from app.domain.catalogue import TIERS, render_catalogue_text
from app.domain.economics import HYPOTHESIS_NOTE
from app.security.egress_proxy import BLOCKED_BODY as PROXY_BLOCKED_BODY
from app.service import _META_RE, WELL_KNOWN_PATH
from app.worker.browser_job import BLOCKED_BODY, USER_AGENT_SUFFIX

ROOT = Path(__file__).resolve().parents[2]
# The old product name in customer-facing text. SHIPCHECK_* environment variables, the ShipcheckService class and
# the proxy's internal X-Shipcheck-* headers are internal identifiers and stay as they are.
OLD_NAME = re.compile(r"SHIPCHECK(?!_)|ShipCheck")

CUSTOMER_FACING_MODULES = [
    "app/agent/chat.py", "app/agent/main.py", "app/agent/register.py", "app/api/main.py", "app/api/render.py",
    "app/domain/catalogue.py", "app/domain/economics.py", "app/domain/guidance.py", "app/domain/render_text.py",
    "app/main.py", "app/service.py", "app/worker/browser_job.py", "app/worker/loop.py",
    "app/security/egress_proxy.py",
]
TEMPLATES = sorted((ROOT / "app" / "api" / "templates").glob("*.html"))


def _strings_without_docstrings(path: Path) -> Iterator[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and id(node) not in docstrings:
            if isinstance(node.value, str):
                yield node.lineno, node.value
            elif isinstance(node.value, bytes):
                yield node.lineno, node.value.decode("utf-8", "replace")


def test_brand_json_is_the_single_product_source() -> None:
    assert brand.PRODUCT == "FIXVERI"
    assert brand.DOMAIN == "fixveri.com" and brand.URL == "https://fixveri.com"
    assert brand.SLOGAN == "Find it. Fix it. Verify it."
    assert brand.CATEGORY == "Intelligent Debugging Engine"


@pytest.mark.parametrize("rel", CUSTOMER_FACING_MODULES)
def test_customer_facing_strings_carry_no_old_product_name(rel: str) -> None:
    hits = [(line, text[:80]) for line, text in _strings_without_docstrings(ROOT / rel) if OLD_NAME.search(text)]
    assert not hits, f"{rel}: {hits}"


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_templates_carry_no_old_product_name(path: Path) -> None:
    assert not OLD_NAME.search(path.read_text(encoding="utf-8"))


def test_literal_product_name_in_text_templates_matches_brand_json() -> None:
    """guidance.py and landing.html hold the literal name inside long text templates: pin it to brand.json."""
    for rel in ("app/domain/guidance.py", "app/api/templates/landing.html"):
        assert brand.PRODUCT in (ROOT / rel).read_text(encoding="utf-8"), rel


def test_agent_profile_comes_from_brand() -> None:
    assert HELP.startswith(f"**{brand.PRODUCT}**: {brand.SLOGAN}")
    assert AGENT_DESCRIPTION.startswith(f"{brand.PRODUCT} ({brand.CATEGORY}): {brand.SLOGAN}")
    assert len(AGENT_DESCRIPTION) <= 300  # Agentverse AgentProfile.description max_length (registration fails above)
    from uagents_core.registration import AgentProfile  # the real validator Agentverse registration uses

    AgentProfile(description=AGENT_DESCRIPTION, readme=(ROOT / "docs" / "AGENT_README.md").read_text(encoding="ascii"))
    assert brand.PRODUCT in HYPOTHESIS_NOTE


def test_ownership_proof_names_come_from_brand() -> None:
    assert WELL_KNOWN_PATH == brand.WELL_KNOWN_PATH == "/.well-known/fixveri-verification.txt"
    proof = secrets.token_urlsafe(18)  # generated per run: the shape the proof regex accepts
    for page in (f'<meta name="{brand.VERIFICATION_META}" content="{proof}">',
                 f"<meta content='{proof}' name='{brand.VERIFICATION_META}'>"):
        found = [m.group(1) or m.group(2) for m in _META_RE.finditer(page)]
        assert found == [proof], page
    assert not list(_META_RE.finditer(f'<meta name="shipcheck-verification" content="{proof}">'))
    assert not list(_META_RE.finditer(f'<meta name="fixveriXverification" content="{proof}">'))  # name is escaped


def test_browser_identifies_itself_with_the_brand() -> None:
    assert USER_AGENT_SUFFIX.startswith(brand.USER_AGENT_PRODUCT + "/")
    assert BLOCKED_BODY.encode() == PROXY_BLOCKED_BODY  # the runner recognises the proxy's block page


def test_catalogue_tiers_match_brand_json_and_directive_03_prices() -> None:
    brand_tiers = brand.BRAND["tiers"]
    assert [t.key for t in TIERS] == [t["id"] for t in brand_tiers] == ["ONE", "DEV", "SUPER", "ENTERPRISE"]
    assert [t.name for t in TIERS] == [t["name"] for t in brand_tiers]
    assert [t.indicative_monthly_gbp for t in TIERS] == [Decimal(t["price_gbp"]) for t in brand_tiers]
    assert [t.indicative_monthly_gbp for t in TIERS] == [Decimal("9"), Decimal("29"), Decimal("79"), Decimal("499")]
    assert TIERS[-1].price_is_floor
    assert render_catalogue_text().startswith(f"{brand.PRODUCT} plans")


def test_agentverse_readme_is_ascii_branded_and_carries_the_badges() -> None:
    readme = (ROOT / "docs" / "AGENT_README.md").read_bytes().decode("ascii")  # uagents opens it with the OS codec
    assert brand.PRODUCT in readme and not OLD_NAME.search(readme)
    assert "![tag:innovationlab](https://img.shields.io/badge/innovationlab-3D8BD3)" in readme
    assert "![tag:hackathon](https://img.shields.io/badge/hackathon-5F43F1)" in readme
    assert brand.WELL_KNOWN_PATH in readme


def test_internal_identifiers_are_preserved() -> None:
    config = (ROOT / "app" / "config.py").read_text(encoding="utf-8")
    assert "SHIPCHECK_KILL_SWITCH" in config and "SHIPCHECK_SECRET_KEY" in config
