"""Controlled demo fixtures (Directive D): synthetic, owner-controlled test sites for SHIPCHECK.

fixtures.sites  - pure site content: hosts, FIXTURE_DEFAULTS, fixture_url(), page responses.
fixtures.server - FixtureServer: serves the sites on 127.0.0.1 only, routed by HTTP Host header;
                  CLI: python -m fixtures.server --port 8701

The sites are synthetic (Acme Launch is fictional), never hosted publicly and never counted as users.
Expected per-check outcomes are documented in fixtures/EXPECTED.md.

This package deliberately imports nothing, so `python -m fixtures.server` runs without warnings.
"""
