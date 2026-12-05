"""Sports-data stub. No client, no socket."""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from velocity.feeds.base import FeedNotWired
from velocity.models import LiveEvent


class SportsFeed:
    """Placeholder for a live sports tape.

    ``live_events`` raises ``FeedNotWired``. Wire a read-only adapter in a
    later phase and keep it out of the unit tests.
    """

    def live_events(self, now: Optional[datetime] = None) -> List[LiveEvent]:
        raise FeedNotWired(
            "Sports feed is not wired. This stub does not open a connection."
        )
