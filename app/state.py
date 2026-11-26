"""Process-wide shared state primitives.

The service keeps all mutable data in a single process (the Compose setup runs
one Uvicorn worker).  A monotonic sequence number orders every state-changing
event so that ticket creation, ride confirmation, outage reports and
sign-offs can be compared deterministically — in particular when deciding
whether a test ride was confirmed *after* a ticket was opened or *before* an
outage invalidated it.
"""

from __future__ import annotations

import threading

_sequence_lock = threading.Lock()
_sequence_value = 0


def next_sequence() -> int:
    """Return a process-wide strictly increasing positive sequence number."""

    global _sequence_value
    with _sequence_lock:
        _sequence_value += 1
        return _sequence_value
