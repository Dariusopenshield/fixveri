"""Single source of version identifiers recorded in every result, report and manifest."""

APP_VERSION = "0.1.0"

# Bump whenever any C1-C5 predicate, tolerance or reason code changes. Retest comparison
# treats results produced by different evaluator versions as NOT comparable.
EVALUATOR_VERSION = "eval-1"

# Bump whenever the browser observation contract or runner behaviour changes.
RUNNER_VERSION = "runner-1"

# Report / manifest schema version.
REPORT_SCHEMA_VERSION = "report-1"

# Deterministic guidance + repair-prompt templates (Directive 02).
GUIDANCE_VERSION = "guide-1"
