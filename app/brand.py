"""Customer-facing brand (Directive 03), loaded once from ``brand.json`` at the repository root.

Only presentation text reads from here: chat replies, the agent profile, reports, page titles, the ownership-proof
tag name and the browser user agent. Internal identifiers are deliberately NOT renamed: the ``app`` package,
``SHIPCHECK_*`` environment variables, database and file names, keychain entries, agent seeds and addresses.
``tests/unit/test_brand.py`` fails if customer-facing text drifts from ``brand.json``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

BRAND_FILE = Path(__file__).resolve().parent.parent / "brand.json"


def load_brand(path: Path = BRAND_FILE) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    for key in ("product_name", "domain", "url", "slogan", "category", "agent", "verification", "user_agent_product"):
        if key not in data:
            raise ValueError(f"brand.json is missing {key!r}")
    return data


BRAND: dict[str, Any] = load_brand()

PRODUCT: str = BRAND["product_name"]
DOMAIN: str = BRAND["domain"]
URL: str = BRAND["url"]
SLOGAN: str = BRAND["slogan"]
SECONDARY_SLOGAN: str = BRAND.get("secondary_slogan", "")
CATEGORY: str = BRAND["category"]
PROPOSITION: str = BRAND.get("proposition", "")
AGENT_NAME: str = BRAND["agent"]["name"]
AGENT_HANDLE: str = BRAND["agent"].get("handle") or ""
VERIFICATION_META: str = BRAND["verification"]["meta_name"]
WELL_KNOWN_PATH: str = BRAND["verification"]["well_known_path"]
USER_AGENT_PRODUCT: str = BRAND["user_agent_product"]

__all__ = [
    "AGENT_HANDLE", "AGENT_NAME", "BRAND", "CATEGORY", "DOMAIN", "PRODUCT", "PROPOSITION", "SECONDARY_SLOGAN",
    "SLOGAN", "URL", "USER_AGENT_PRODUCT", "VERIFICATION_META", "WELL_KNOWN_PATH", "load_brand",
]
