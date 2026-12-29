"""Fase 12 parallell-drift — sammenligning og monitoring.

Eksponerer to kjerne-API-er:

- ``compare`` / ``CompareReport`` — ad-hoc diff bedrock signals.json mot
  cot-explorers signals.json + agri_signals.json (manuell bruk via
  ``scripts/compare_signals_daily.py``).
- ``run_monitor`` / ``MonitorReport`` — daglig helsesjekk av fetchere,
  jobber og bot.
"""

from bedrock.parallel.compare import (
    CompareReport,
    DiffEntry,
    NormalizedSignal,
    compare,
    format_compare_json,
    format_compare_markdown,
)
from bedrock.parallel.monitor import (
    CheckResult,
    MonitorReport,
    check_failed_jobs,
    check_fetcher_freshness,
    format_monitor_json,
    format_monitor_text,
    run_monitor,
)

__all__ = [
    "CheckResult",
    "CompareReport",
    "DiffEntry",
    "MonitorReport",
    "NormalizedSignal",
    "check_failed_jobs",
    "check_fetcher_freshness",
    "compare",
    "format_compare_json",
    "format_compare_markdown",
    "format_monitor_json",
    "format_monitor_text",
    "run_monitor",
]
