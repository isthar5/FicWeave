"""P0.6 personal translation library: fandom registry, knowledge, works, memory and events.

Data types are kept apart on purpose: terminology (names), translation_memory (confirmed
sentence pairs), user_preferences (how the reader wants things said), reading_events
(behaviour), work_settings (AU of one story) and translation_runs/caches (bookkeeping).
A translation cache is never promoted to memory without an explicit status decision.
"""
from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

__version__ = '0.6.0'
