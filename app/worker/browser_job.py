"""Isolated browser job: runs in a separate, minimal-environment subprocess.

Contract (Directive G):
  * Input: one immutable JSON job spec on stdin (validated target, approved hosts, expectations,
    the egress proxy address). No credentials, no provider keys, no database access.
  * Output: one JSON document on stdout with typed observations (never free-form instructions)
    and the file names of any screenshots written to the given output directory.
  * All browser traffic goes through the egress proxy (the only network path); loopback is NOT
    bypassed. Only GET/HEAD requests are let through; popups are closed, downloads refused,
    service workers blocked, dialogs dismissed. Fresh contexts, no cookies or storage reuse.
  * The parent process enforces the overall deadline and kills this process tree on timeout or
    cancellation; this process additionally bounds every navigation.
"""

from __future__ import annotations

import json
import re
import sys
import time
from typing import Any
from urllib.parse import urlsplit

# Kept equal to brand.json user_agent_product by tests/unit/test_brand.py (the confined runner reads no files).
USER_AGENT_SUFFIX = "FIXVERI/0.1 (+read-only diagnostic; authorised by site owner)"
BLOCKED_BODY = "blocked by FIXVERI egress policy"
MAX_HEADINGS = 25
MAX_CANDIDATES = 10

_ARIA_LINE = re.compile(r'^\s*-\s*(link|button)\s+"((?:[^"\\]|\\.)*)"')


def _host(url: str | None) -> str | None:
    if not url:
        return None
    try:
        return (urlsplit(url).hostname or "").lower() or None
    except ValueError:
        return None


def _strip_query(url: str | None) -> str | None:
    if not url:
        return url
    try:
        p = urlsplit(url)
    except ValueError:
        return None
    netloc = p.hostname or ""
    if p.port:
        netloc = f"{netloc}:{p.port}"
    return f"{p.scheme}://{netloc}{p.path or '/'}"


def _map_error(message: str) -> str:
    m = message or ""
    if "Timeout" in m or "timeout" in m:
        return "NAV_TIMEOUT"
    if "ERR_TUNNEL_CONNECTION_FAILED" in m or "ERR_PROXY_CONNECTION_FAILED" in m:
        return "TUNNEL_FAILED"  # refined by the parent using egress-proxy decisions
    if "ERR_BLOCKED_BY_CLIENT" in m or "ERR_BLOCKED_BY_RESPONSE" in m:
        return "BLOCKED_BY_POLICY"
    if "ERR_TOO_MANY_REDIRECTS" in m:
        return "TOO_MANY_REDIRECTS"
    if "ERR_NAME_NOT_RESOLVED" in m or "ERR_NAME_RESOLUTION_FAILED" in m:
        return "DNS_FAILED"
    if "ERR_CERT" in m or "ERR_SSL" in m:
        return "TLS_ERROR"
    if any(k in m for k in ("ERR_CONNECTION_REFUSED", "ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED",
                            "ERR_EMPTY_RESPONSE", "ERR_ADDRESS_UNREACHABLE", "ERR_CONNECTION_TIMED_OUT")):
        return "CONNECTION_FAILED"
    return "NAVIGATION_ERROR"


class Guard:
    """Per-context request policy: GET/HEAD only, host allow-list, request cap."""

    def __init__(self, allowed_hosts: set[str], max_requests: int) -> None:
        self.allowed_hosts = allowed_hosts
        self.max_requests = max_requests
        self.count = 0
        self.blocked = 0
        self.cap_hit = False

    def handle(self, route: Any) -> None:
        req = route.request
        self.count += 1
        if self.count > self.max_requests:
            self.cap_hit = True
            self.blocked += 1
            route.abort("blockedbyclient")
            return
        if req.method not in ("GET", "HEAD"):
            self.blocked += 1
            route.abort("blockedbyclient")
            return
        if req.is_navigation_request() and req.frame == req.frame.page.main_frame:
            if _host(req.url) not in self.allowed_hosts:
                self.blocked += 1
                route.abort("blockedbyclient")
                return
        route.continue_()


def _user_agent(browser: Any, *, mobile: bool) -> str:
    """Browser-compatible UA that still identifies SHIPCHECK honestly to the site owner."""
    major = str(browser.version).split(".")[0] or "0"
    platform = "Linux; Android 14; Pixel 8" if mobile else "Windows NT 10.0; Win64; x64"
    mobile_token = " Mobile" if mobile else ""
    return (f"Mozilla/5.0 ({platform}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0"
            f"{mobile_token} Safari/537.36 {USER_AGENT_SUFFIX}")


def _new_context(browser: Any, spec: dict[str, Any], *, mobile: bool) -> tuple[Any, Guard]:
    vw, vh = spec["mobile_viewport"] if mobile else spec["desktop_viewport"]
    ctx = browser.new_context(
        viewport={"width": vw, "height": vh},
        is_mobile=mobile,
        has_touch=mobile,
        device_scale_factor=2 if mobile else 1,
        accept_downloads=False,
        service_workers="block",
        ignore_https_errors=False,
        locale="en-GB",
        user_agent=_user_agent(browser, mobile=mobile),
    )
    ctx.set_default_navigation_timeout(spec["nav_timeout_ms"])
    ctx.set_default_timeout(spec["nav_timeout_ms"])
    guard = Guard(set(spec["navigation_hosts"]), spec["max_requests"])
    ctx.route("**/*", guard.handle)
    # Popups (window.open / target=_blank) are closed immediately: we never interact with them.
    ctx.on("page", lambda p: p.close() if p.opener() is not None else None)
    return ctx, guard


def _navigate(page: Any, url: str, spec: dict[str, Any]) -> dict[str, Any]:
    chain: list[str] = []

    def on_request(req: Any) -> None:
        if req.is_navigation_request() and req.frame == page.main_frame:
            chain.append(req.url)

    page.on("request", on_request)
    page.on("dialog", lambda d: d.dismiss())
    t0 = time.monotonic()
    out: dict[str, Any] = {"requested_url": _strip_query(url), "final_url": None, "status": None,
                           "redirect_chain": [], "navigation_error": None}
    try:
        resp = page.goto(url, wait_until="load", timeout=spec["nav_timeout_ms"])
        try:  # let client-rendered apps settle, bounded
            page.wait_for_load_state("networkidle", timeout=min(3000, spec["nav_timeout_ms"]))
        except Exception:  # noqa: BLE001, S110 - settling is best-effort
            pass
        out["final_url"] = _strip_query(page.url)
        if resp is not None:
            out["status"] = resp.status
            if resp.status == 403:
                try:
                    if resp.text().strip() == BLOCKED_BODY:
                        out["navigation_error"] = "BLOCKED_BY_POLICY"
                        out["status"] = None
                except Exception:  # noqa: BLE001, S110
                    pass
    except Exception as exc:  # noqa: BLE001 - mapped to a controlled error code
        out["navigation_error"] = _map_error(str(exc))
        # If the browser was redirected towards a host outside the approved scope, report where it
        # tried to go (without query) instead of a generic block: the evaluator marks it out of scope.
        if chain:
            last = chain[-1]
            if _host(last) not in set(spec["navigation_hosts"]):
                out["final_url"] = _strip_query(last)
                out["navigation_error"] = None
    hops = [_strip_query(u) for u in chain]
    out["redirect_chain"] = [h for h in hops if h][: spec["max_redirects"] + 2]
    # Bounded redirects: more hops than allowed is reported, even if the browser eventually loaded a page.
    if len(chain) - 1 > spec["max_redirects"] and out["navigation_error"] is None:
        out["navigation_error"] = "TOO_MANY_REDIRECTS"
    out["duration_ms"] = int((time.monotonic() - t0) * 1000)
    return out


def _collect_page(page: Any, spec: dict[str, Any]) -> dict[str, Any]:
    data = page.evaluate(
        """(maxHeadings) => {
          const vis = (el) => {
            const s = getComputedStyle(el); const r = el.getBoundingClientRect();
            return s.visibility !== 'hidden' && s.display !== 'none' && parseFloat(s.opacity || '1') > 0
              && r.width > 0 && r.height > 0;
          };
          const hs = [];
          for (const el of document.querySelectorAll('h1,h2,h3,[role="heading"]')) {
            if (hs.length >= maxHeadings) break;
            if (vis(el)) { const t = (el.innerText || '').trim().slice(0, 200); if (t) hs.push(t); }
          }
          const de = document.documentElement;
          return {
            headings: hs,
            body_text: (document.body ? document.body.innerText : '').slice(0, 20000),
            scroll_width: de ? de.scrollWidth : null,
            client_width: de ? de.clientWidth : null,
          };
        }""",
        MAX_HEADINGS,
    )
    norm = lambda s: " ".join(str(s).casefold().split())  # noqa: E731
    expected = norm(spec["expected_heading"])
    data["expected_text_visible"] = expected in norm(data.get("body_text", "")) if expected else None
    data.pop("body_text", None)
    data["cta_candidates"] = _cta_candidates(page, spec["cta_name"])
    return data


def _cta_candidates(page: Any, name: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for role in ("link", "button"):
        loc = page.get_by_role(role, name=name, include_hidden=True)  # case-insensitive substring
        try:
            n = min(loc.count(), MAX_CANDIDATES)
        except Exception:  # noqa: BLE001
            n = 0
        for i in range(n):
            el = loc.nth(i)
            try:
                visible = el.is_visible()
                acc_name = name
                try:
                    snap = el.aria_snapshot(timeout=2000)
                    m = _ARIA_LINE.match(snap.splitlines()[0]) if snap else None
                    if m:
                        acc_name = m.group(2).replace('\\"', '"')
                    elif not visible:
                        acc_name = (el.get_attribute("aria-label") or el.inner_text(timeout=1000) or name).strip()
                except Exception:  # noqa: BLE001 - hidden elements have no snapshot
                    acc_name = (el.get_attribute("aria-label") or el.text_content(timeout=1000) or name).strip()
                href = el.evaluate("e => (e.href && typeof e.href === 'string') ? e.href : null") if role == "link" else None
                out.append({"role": role, "name": acc_name[:120], "href": _strip_query(href) if href else None,
                            "visible": bool(visible)})
            except Exception:  # noqa: BLE001, S112 - a candidate that cannot be inspected is skipped
                continue
    return out


def _screenshot(page: Any, max_bytes: int) -> str | None:
    """Viewport-only PNG returned as base64 (the runner never writes to the evidence store)."""
    import base64

    try:
        data = page.screenshot(type="png", full_page=False, timeout=10000, animations="disabled")
    except Exception:  # noqa: BLE001
        return None
    if len(data) > max_bytes:
        return None
    return base64.b64encode(data).decode("ascii")


def run(spec: dict[str, Any]) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    result: dict[str, Any] = {"browser_version": None, "desktop": None, "mobile": None, "destination": None,
                              "artifacts": [], "error_code": None, "error_detail": None, "requests_blocked": 0,
                              "request_cap_hit": False}
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            proxy={"server": spec["proxy"], "bypass": "<-loopback>"},
            args=[
                "--disable-quic",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-domain-reliability",
                "--disable-sync",
                "--no-pings",
                "--no-first-run",
            ],
        )
        try:
            result["browser_version"] = browser.version
            # ---- desktop pass: C1, C2, C4 ----
            ctx, guard = _new_context(browser, spec, mobile=False)
            try:
                page = ctx.new_page()
                nav = _navigate(page, spec["target_url"], spec)
                desk: dict[str, Any] = {"viewport": "desktop", "width": spec["desktop_viewport"][0],
                                        "height": spec["desktop_viewport"][1], **nav}
                loaded = nav["navigation_error"] is None and nav["status"] is not None
                if loaded and _host(nav["final_url"]) in set(spec["navigation_hosts"]):
                    page_data = _collect_page(page, spec)
                    desk.update({
                        "visible_headings": page_data["headings"],
                        "expected_text_visible": page_data["expected_text_visible"],
                        "document_scroll_width": page_data["scroll_width"],
                        "viewport_client_width": page_data["client_width"],
                        "cta_candidates": page_data["cta_candidates"],
                    })
                    if spec["screenshots"]:
                        shot = _screenshot(page, spec["max_artifact_bytes"])
                        if shot:
                            result["artifacts"].append({"kind": "screenshot_desktop", "png_b64": shot})
                result["desktop"] = desk
                # ---- approved CTA destination (in scope by construction; read-only GET) ----
                if loaded and nav["status"] is not None and 200 <= nav["status"] <= 299:
                    dpage = ctx.new_page()
                    dnav = _navigate(dpage, spec["cta_destination"], spec)
                    result["destination"] = dnav
                result["requests_blocked"] += guard.blocked
                result["request_cap_hit"] = result["request_cap_hit"] or guard.cap_hit
            finally:
                ctx.close()
            # ---- mobile pass: C3 ----
            ctx, guard = _new_context(browser, spec, mobile=True)
            try:
                page = ctx.new_page()
                nav = _navigate(page, spec["target_url"], spec)
                mob: dict[str, Any] = {"viewport": "mobile", "width": spec["mobile_viewport"][0],
                                       "height": spec["mobile_viewport"][1], **nav}
                if nav["navigation_error"] is None and nav["status"] is not None and \
                        _host(nav["final_url"]) in set(spec["navigation_hosts"]):
                    dims = page.evaluate(
                        "() => ({sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth})"
                    )
                    mob["document_scroll_width"] = dims["sw"]
                    mob["viewport_client_width"] = dims["cw"]
                    if spec["screenshots"]:
                        shot = _screenshot(page, spec["max_artifact_bytes"])
                        if shot:
                            result["artifacts"].append({"kind": "screenshot_mobile", "png_b64": shot})
                result["mobile"] = mob
                result["requests_blocked"] += guard.blocked
                result["request_cap_hit"] = result["request_cap_hit"] or guard.cap_hit
            finally:
                ctx.close()
        finally:
            browser.close()
    if result["request_cap_hit"]:
        result["error_code"] = "REQUEST_CAP"
    return result


def main() -> int:
    raw = sys.stdin.read()
    try:
        spec = json.loads(raw)
    except json.JSONDecodeError:
        print(json.dumps({"error_code": "RUNNER_CRASH", "error_detail": "invalid job spec"}))
        return 2
    try:
        result = run(spec)
    except Exception as exc:  # noqa: BLE001 - reported as a controlled runner error
        result = {"error_code": "RUNNER_CRASH", "error_detail": type(exc).__name__ + ": " + str(exc)[:300]}
    sys.stdout.write(json.dumps(result))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
