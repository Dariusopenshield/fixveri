"""Build the FIXVERI static site: web/src -> web/dist (Python standard library only).

Usage (from the project root):
    uv run python web/build.py                  # fails if the agent URL or address is not registered yet
    uv run python web/build.py --allow-pending  # PREVIEW ONLY, never deploy publicly: uses https://asi1.ai/
                                                # and "registration pending", adds <meta name="robots"
                                                # content="noindex"> and a visible preview banner

What it does, in order:
1. Reads brand.json from the project root (the single source of brand truth).
2. Recreates web/dist (only web/dist is ever deleted) as a copy of web/src.
3. Replaces {{ASI_ONE_URL}}, {{AGENT_ADDRESS}}, {{AGENT_HANDLE}} and {{DEMO_AVAILABILITY}} in every .html file
   (HTML-escaped). In a pending build, {{DEMO_AVAILABILITY}} says the demo is not reachable yet instead of "today".
4. Adds a content-hash query (?v=...) to every "/assets/..." reference in HTML, because /assets/* is served
   with a one-year immutable cache.
5. Copies web/vercel.json to web/dist/vercel.json.
6. Fails (exit 1) if any {{...}} token remains, if an HTML file breaks the production CSP (inline script or
   style, style="" or on*="" attributes, javascript: URLs, remote subresources), or if index.html disagrees
   with brand.json (names, slogans, prices, taglines, disclaimer, sponsor statuses).
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import shutil
import sys
from pathlib import Path

WEB = Path(__file__).resolve().parent
ROOT = WEB.parent
SRC = WEB / "src"
DIST = WEB / "dist"
BRAND = ROOT / "brand.json"
VERCEL = WEB / "vercel.json"

PENDING_URL = "https://asi1.ai/"
PENDING_TEXT = "registration pending"
DEMO_TODAY = "The demo is free to try in ASI:One today."
DEMO_PENDING = "The demo will be free to try in ASI:One once the FIXVERI agent registration is complete."
PREVIEW_META = '<meta name="robots" content="noindex, nofollow">'
PREVIEW_BANNER = (
    '<div class="preview-banner" role="note"><strong>Preview:</strong> agent registration pending, so '
    "diagnostic links open the ASI:One home page, not FIXVERI.</div>"
)
TEXT_SUFFIXES = {".html", ".css", ".js", ".json", ".svg", ".txt", ".xml", ".webmanifest", ".md"}
IGNORE = shutil.ignore_patterns(".DS_Store", "Thumbs.db", "desktop.ini", "*.tmp", "*~")

TOKEN_RE = re.compile(r"\{\{[^{}\n]{0,80}\}\}")
TAG_RE = re.compile(r"<([a-zA-Z][a-zA-Z0-9-]*)(\s[^<>]*)?>", re.S)
ATTR_RE = re.compile(r"""([^\s=/>"']+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s>]+))?""")
ASSET_REF_RE = re.compile(r"""(?P<attr>(?:href|src)=")(?P<path>/assets/[^"?#]+)(?P<rest>[^"]*)(?P<q>")""")


class BuildError(Exception):
    pass


def log(msg: str) -> None:
    print(f"[build] {msg}")


def load_brand() -> dict:
    try:
        return json.loads(BRAND.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BuildError(f"brand.json not found at {BRAND}") from exc
    except json.JSONDecodeError as exc:
        raise BuildError(f"brand.json is not valid JSON: {exc}") from exc


def resolve_agent(brand: dict, allow_pending: bool) -> tuple[dict[str, str], bool]:
    """Return the token values and whether this is a pending (preview) build."""
    agent = brand.get("agent") or {}
    url = agent.get("asi_one_url")
    address = agent.get("address")
    handle = agent.get("handle")
    missing = [name for name, value in (("agent.asi_one_url", url), ("agent.address", address)) if not value]
    pending = bool(missing)
    if missing:
        if not allow_pending:
            raise SystemExit(
                f"[build] ERROR: {', '.join(missing)} is null in brand.json. Register the agent first, "
                "or pass --allow-pending for a preview build."
            )
        print(
            f"[build] WARNING: {', '.join(missing)} not set; using {PENDING_URL!r} and {PENDING_TEXT!r}. "
            "This build is a preview, not the release.",
            file=sys.stderr,
        )
        url = url or PENDING_URL
        address = address or PENDING_TEXT
    handle = handle or PENDING_TEXT
    if not re.match(r"^https://[^\s\"'<>]+$", url):
        raise BuildError(f"agent.asi_one_url must be an https:// URL, got {url!r}")
    values = {
        "ASI_ONE_URL": url,
        "AGENT_ADDRESS": address,
        "AGENT_HANDLE": handle,
        "DEMO_AVAILABILITY": DEMO_PENDING if pending else DEMO_TODAY,
    }
    return values, pending


def recreate_dist() -> None:
    dist = DIST.resolve()
    if dist.parent != WEB or dist.name != "dist":
        raise BuildError(f"refusing to delete unexpected path {dist}")
    if DIST.is_symlink():
        raise BuildError("web/dist is a symlink; refusing to delete through it")
    if DIST.exists():
        shutil.rmtree(DIST)
    shutil.copytree(SRC, DIST, ignore=IGNORE)


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def bust_assets(text: str) -> str:
    def repl(m: re.Match[str]) -> str:
        target = DIST / m.group("path").lstrip("/")
        if not target.is_file():
            # Missing asset: leave the reference so the check below reports it.
            return m.group(0)
        if m.group("rest"):
            return m.group(0)
        return f'{m.group("attr")}{m.group("path")}?v={file_hash(target)}{m.group("q")}'

    return ASSET_REF_RE.sub(repl, text)


def mark_preview(text: str) -> str:
    """Pending builds: never indexable, and a visible banner says the agent link is not live yet."""
    if 'name="robots"' not in text:
        text = text.replace("</head>", f"{PREVIEW_META}\n</head>", 1)
    # Inside the banner landmark (header), so no content sits outside a landmark; body as a fallback.
    m = re.search(r"<header\b[^>]*>\n?", text) or re.search(r"<body[^>]*>\n?", text)
    if m:
        text = text[: m.end()] + PREVIEW_BANNER + "\n" + text[m.end():]
    return text


def render_html(values: dict[str, str], pending: bool) -> list[Path]:
    pages = sorted(DIST.rglob("*.html"))
    for page in pages:
        text = page.read_text(encoding="utf-8")
        for key, value in values.items():
            text = text.replace("{{" + key + "}}", html.escape(value, quote=True))
        if pending:
            text = mark_preview(text)
        text = bust_assets(text)
        page.write_text(text, encoding="utf-8", newline="\n")
    return pages


# ---------------------------------------------------------------------------------------------- checks


def check_tokens() -> list[str]:
    problems = []
    for path in sorted(DIST.rglob("*")):
        if path.is_file() and path.suffix.lower() in TEXT_SUFFIXES:
            text = path.read_text(encoding="utf-8", errors="replace")
            for m in TOKEN_RE.finditer(text):
                problems.append(f"{path.relative_to(DIST)}: unreplaced token {m.group(0)}")
    return problems


def _attrs(raw: str | None) -> list[tuple[str, str]]:
    out = []
    for m in ATTR_RE.finditer(raw or ""):
        name = m.group(1).lower()
        value = m.group(2) or ""
        if value[:1] in "\"'":
            value = value[1:-1]
        out.append((name, html.unescape(value)))
    return out


def check_csp(page: Path) -> list[str]:
    rel = page.relative_to(DIST)
    text = page.read_text(encoding="utf-8")
    problems = []
    if re.search(r"<style[\s>]", text, re.I):
        problems.append(f"{rel}: inline <style> block")
    if "javascript:" in text.lower():
        problems.append(f"{rel}: javascript: URL")
    for m in TAG_RE.finditer(text):
        tag = m.group(1).lower()
        attrs = _attrs(m.group(2))
        names = {n for n, _ in attrs}
        values = dict(attrs)
        if tag == "script" and "src" not in names:
            problems.append(f"{rel}: inline <script> block")
        if "style" in names:
            problems.append(f"{rel}: style=\"\" attribute on <{tag}>")
        for n in names:
            if n.startswith("on") and len(n) > 2:
                problems.append(f"{rel}: event attribute {n}=\"\" on <{tag}>")
        # Subresources must be same-origin (the CSP blocks anything else at runtime).
        loads = []
        if tag in {"script", "img", "source", "iframe", "audio", "video", "embed"} and "src" in values:
            loads.append(values["src"])
        if tag == "img" and "srcset" in values:
            loads.append(values["srcset"])
        if tag == "link":
            rels = values.get("rel", "").lower().split()
            if {"stylesheet", "icon", "apple-touch-icon", "preload", "modulepreload", "manifest"} & set(rels):
                loads.append(values.get("href", ""))
        for url in loads:
            if re.match(r"^\s*(https?:)?//", url, re.I):
                problems.append(f"{rel}: remote subresource {url!r} on <{tag}>")
            elif url.startswith("/") and not (DIST / url.split("?")[0].split("#")[0].lstrip("/")).is_file():
                problems.append(f"{rel}: missing local file {url!r} on <{tag}>")
    return problems


def check_css() -> list[str]:
    problems = []
    for css in sorted(DIST.rglob("*.css")):
        text = css.read_text(encoding="utf-8")
        for m in re.finditer(r"url\(\s*['\"]?([^)'\"]+)", text):
            if re.match(r"^(https?:)?//", m.group(1), re.I):
                problems.append(f"{css.relative_to(DIST)}: remote url({m.group(1)})")
        if re.search(r"@import\s+(url\()?\s*['\"]?(https?:)?//", text, re.I):
            problems.append(f"{css.relative_to(DIST)}: remote @import")
    return problems


def _visible_text(markup: str) -> str:
    markup = re.sub(r"<wbr\s*/?>", "", markup, flags=re.I)  # a line-break hint, not a space
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


def _li_blocks(markup: str, start_re: str) -> list[tuple[str, str]]:
    """(start tag, inner HTML) of every <li> whose start tag matches start_re, honouring nested <li> elements."""
    blocks = []
    for start in re.finditer(start_re, markup, re.S):
        depth = 0
        for m in re.finditer(r"<(/?)li\b[^>]*>", markup[start.start():], re.I):
            depth += -1 if m.group(1) else 1
            if depth == 0:
                blocks.append((start.group(0), markup[start.end(): start.start() + m.start()]))
                break
    return blocks


def check_brand(brand: dict) -> list[str]:
    index = DIST / "index.html"
    if not index.is_file():
        return ["index.html is missing"]
    markup = index.read_text(encoding="utf-8")
    text = _visible_text(markup)
    problems = []

    def need(fragment: str, what: str) -> None:
        if " ".join(fragment.split()) not in text:
            problems.append(f"index.html does not show {what}: {fragment!r}")

    for key in ("product_name", "slogan", "secondary_slogan", "category", "proposition", "pricing_disclaimer"):
        need(brand[key], key)
    # Each pricing card must carry its own tier's name, price, tagline and status badge.
    cards = {}
    for _, card in _li_blocks(markup, r'<li class="tier(?:\s[^"]*)?">'):
        name_m = re.search(r"<h3>(.*?)</h3>", card, re.S)
        amount_m = re.search(r'<span class="amount">(.*?)</span>', card, re.S)
        badge_m = re.search(r'<span class="badge[^"]*">(.*?)</span>', card, re.S)
        if name_m:
            cards[_visible_text(name_m.group(1))] = {
                "amount": _visible_text(amount_m.group(1)) if amount_m else None,
                "badge": _visible_text(badge_m.group(1)) if badge_m else None,
                "text": _visible_text(card),
            }
    tier_names = {t["name"] for t in brand.get("tiers", [])}
    if set(cards) != tier_names:
        problems.append(f"pricing cards {sorted(cards)} do not match brand.json tiers {sorted(tier_names)}")
    for tier in brand.get("tiers", []):
        card = cards.get(tier["name"])
        if card is None:
            continue
        built = tier["status"].startswith("pilot slice built")
        want_badge = "Pilot slice built" if built else "Planned"
        if card["amount"] != f"£{tier['price_gbp']}":
            problems.append(f"tier {tier['id']}: card shows {card['amount']!r}, brand.json says £{tier['price_gbp']}")
        if card["badge"] != want_badge:
            problems.append(f"tier {tier['id']}: badge {card['badge']!r}, expected {want_badge!r}")
        if " ".join(tier["tagline"].split()) not in card["text"]:
            problems.append(f"tier {tier['id']}: card does not show its tagline {tier['tagline']!r}")
        if not built and "Planned scope" not in card["text"]:
            problems.append(f"tier {tier['id']}: a planned tier must label its scope 'Planned scope'")
    if brand.get("free_first_diagnostic") == "proposed":
        need("Your first diagnostic free", "the free first diagnostic")
        need("Proposed", "the 'Proposed' status of the free first diagnostic")
    need(brand["verification"]["well_known_path"], "the ownership-proof well-known path")

    expected = {s["name"]: s["status"] for s in brand.get("sponsors", [])}
    found: dict[str, str] = {}
    for start_tag, inner in _li_blocks(markup, r"<li\b[^>]*\bdata-sponsor=[^>]*>"):
        values = dict(_attrs(start_tag[3:-1]))
        name, status = values["data-sponsor"], values.get("data-status", "")
        found[name] = status
        badge_m = re.search(r'<span class="badge[^"]*">(.*?)</span>', inner, re.S)
        badge = _visible_text(badge_m.group(1)) if badge_m else None
        if badge != status.capitalize():
            problems.append(f"sponsor {name!r}: visible badge {badge!r} does not match data-status {status!r}")
        if name not in _visible_text(inner):
            problems.append(f"sponsor {name!r}: card does not show the name")
    if found != expected:
        for name in sorted(set(expected) | set(found)):
            if expected.get(name) != found.get(name):
                problems.append(
                    f"sponsor {name!r}: brand.json says {expected.get(name)!r}, index.html says {found.get(name)!r}"
                )
    for name, status in expected.items():
        need(name, f"sponsor {name}")
    if "agent does today" in text:
        problems.append("index.html claims the agent works 'today'; that is only true after registration")
    banned = re.compile(r"(?<!\w)(guaranteed|proven|trusted by|ai-powered verdicts?)(?!\w)|(?<!\d)100\s?%", re.I)
    for m in banned.finditer(text):
        problems.append(f"index.html uses a banned claim: {m.group(0)!r}")
    return problems


def check_preview(pages: list[Path], pending: bool) -> list[str]:
    """A pending build must be marked on every page; a release build must carry no preview marks."""
    problems = []
    for page in pages:
        text = page.read_text(encoding="utf-8")
        rel = page.relative_to(DIST)
        has_banner = 'class="preview-banner"' in text
        if pending and not has_banner:
            problems.append(f"{rel}: pending build without the preview banner")
        if pending and not re.search(r'<meta name="robots" content="noindex', text):
            problems.append(f"{rel}: pending build without noindex")
        if not pending and has_banner:
            problems.append(f"{rel}: release build still carries the preview banner")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the FIXVERI static site into web/dist.")
    parser.add_argument("--allow-pending", action="store_true",
                        help="build with placeholder agent details when the agent is not registered yet")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # "£" in messages must never crash a cp1252 console

    try:
        brand = load_brand()
        values, pending = resolve_agent(brand, args.allow_pending)
        if not (SRC / "index.html").is_file():
            raise BuildError(f"{SRC / 'index.html'} not found")
        recreate_dist()
        pages = render_html(values, pending)
        shutil.copyfile(VERCEL, DIST / "vercel.json")
        json.loads((DIST / "vercel.json").read_text(encoding="utf-8"))  # must stay valid JSON
    except BuildError as exc:
        print(f"[build] ERROR: {exc}", file=sys.stderr)
        return 1

    problems = check_tokens() + check_css() + check_brand(brand) + check_preview(pages, pending)
    for page in pages:
        problems += check_csp(page)
    if problems:
        for p in problems:
            print(f"[build] FAIL: {p}", file=sys.stderr)
        print(f"[build] {len(problems)} problem(s); web/dist is not releasable.", file=sys.stderr)
        return 1

    files = [p for p in DIST.rglob("*") if p.is_file()]
    log(f"OK: {len(files)} files in {DIST.relative_to(ROOT)} ({len(pages)} HTML pages)")
    log(f"ASI:One URL = {values['ASI_ONE_URL']}; address = {values['AGENT_ADDRESS']}; handle = {values['AGENT_HANDLE']}")
    if pending:
        log("PREVIEW build (noindex + preview banner). Do not deploy publicly; register the agent and rebuild.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
