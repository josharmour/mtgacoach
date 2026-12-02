"""MTGA Coach Tesla-Style Autonomous Self-Improvement Flywheel.

Modular loops operating directly on uploaded ``match_bundles``,
``card_facts_wanted``, ``/v1/deck-studies``, and ``tools/decision_benchmark.py``:

- Loop 1 (Knowledge Daemons):
    - ``empirical_studies``: 17Lands-style fleet empirical deck studies
    - ``meta_ranges``: crowdsourced Bayesian opponent-range lookup table
    - ``card_facts_daemon``: continuous demand-prioritized CardFacts compiler
- Loop 2 (Shadow Mode Trigger Harvester & Hindsight Auto-Labeler):
    - ``harvester``: stateful watermark trigger harvester emitting scrubbed JSONL
    - ``hindsight_labeler``: offline hindsight teacher labeling into ``B3-Auto``
- Stage 3A (Fleet Value & Mulligan EV Trainer):
    - ``value_model``: zero-leakage GroupKFold ``V(s)`` & Mulligan EV trainer (<1ms inference)
- Loop 4 (Autonomous Canary Gate):
    - ``canary_gate``: statistically powered ``PROMOTE`` / ``HOLD_NEED_MORE_GAMES`` / ``ROLLBACK`` gate
- Unified CLI:
    - ``pipeline``: ``python -m tools.flywheel.pipeline <subcommand>``
"""

from __future__ import annotations

__all__ = [
    "canary_gate",
    "card_facts_daemon",
    "empirical_studies",
    "harvester",
    "hindsight_labeler",
    "meta_ranges",
    "pipeline",
    "value_model",
]
