"""ESPN sports feed for live game data.

Polls the ESPN public scoreboard API for live NFL, NBA, and other sports.
No authentication required.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

try:
    import httpx
    _HTTPX_AVAILABLE = True
except ImportError:
    _HTTPX_AVAILABLE = False

from velocity.feeds.base import FeedNotWired
from velocity.models import LiveEvent


ESPN_SCOREBOARD_URLS = {
    "nfl": "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard",
    "nba": "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
    "mlb": "https://site.api.espn.com/apis/site/v2/sports/baseball/mlb/scoreboard",
    "nhl": "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard",
    "ncaaf": "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard",
    "ncaab": "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard",
    "soccer": "https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard",
}

DEFAULT_TIMEOUT = 15.0
MAX_RETRIES = 2
RETRY_DELAY = 1.0


@dataclass
class ExtendedLiveEvent:
    """Extended game info beyond the base LiveEvent model."""

    event_id: str
    sport: str
    label: str
    is_live: bool
    home: str
    away: str
    home_score: int
    away_score: int
    quarter: int
    time_remaining: str
    home_win_probability: float
    start_time: Optional[datetime]

    def to_live_event(self) -> LiveEvent:
        """Convert to base LiveEvent model."""
        started = None
        if self.start_time is not None:
            started = self.start_time.timestamp()
        return LiveEvent(
            event_id=self.event_id,
            sport=self.sport,
            label=self.label,
            is_live=self.is_live,
            home=self.home,
            away=self.away,
            home_score=self.home_score,
            away_score=self.away_score,
            start_time=started,
        )


def _parse_espn_event(event: Dict[str, Any], sport: str) -> Optional[ExtendedLiveEvent]:
    """Parse a single ESPN event into ExtendedLiveEvent."""
    event_id = event.get("id", "")
    if not event_id:
        return None

    competitions = event.get("competitions", [])
    if not competitions:
        return None

    comp = competitions[0]
    competitors = {c.get("homeAway", ""): c for c in comp.get("competitors", [])}
    home = competitors.get("home", {})
    away = competitors.get("away", {})

    home_team = home.get("team", {}).get("displayName", "")
    away_team = away.get("team", {}).get("displayName", "")
    home_abbrev = home.get("team", {}).get("abbreviation", "")
    away_abbrev = away.get("team", {}).get("abbreviation", "")

    home_score = int(home.get("score", 0) or 0)
    away_score = int(away.get("score", 0) or 0)

    status = event.get("status", {})
    status_type = status.get("type", {}).get("state", "pre")
    period = status.get("period", 0)
    clock = status.get("displayClock", "0:00")

    is_live = status_type == "in"

    home_wp = 0.5
    if "situation" in comp:
        sit = comp["situation"]
        home_wp = sit.get("lastPlay", {}).get("probability", {}).get(
            "homeWinPercentage", 0.5
        )
    for pred in event.get("predictor", []):
        if "homeTeam" in pred:
            proj = pred["homeTeam"].get("gameProjection", home_wp)
            if isinstance(proj, str):
                try:
                    home_wp = float(proj) / 100.0
                except ValueError:
                    pass
            else:
                home_wp = float(proj) if proj <= 1.0 else float(proj) / 100.0

    start_time: Optional[datetime] = None
    date_str = event.get("date", "")
    if date_str:
        try:
            start_time = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        except ValueError:
            pass

    label = f"{away_abbrev} @ {home_abbrev}"
    if home_score or away_score:
        label = f"{away_abbrev} {away_score} @ {home_abbrev} {home_score}"

    return ExtendedLiveEvent(
        event_id=event_id,
        sport=sport.upper(),
        label=label,
        is_live=is_live,
        home=home_team,
        away=away_team,
        home_score=home_score,
        away_score=away_score,
        quarter=period,
        time_remaining=clock,
        home_win_probability=home_wp,
        start_time=start_time,
    )


class SportsFeed:
    """Read-only ESPN sports feed for live game data."""

    def __init__(
        self,
        sports: Optional[List[str]] = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = MAX_RETRIES,
    ) -> None:
        if not _HTTPX_AVAILABLE:
            raise FeedNotWired(
                "httpx is required for the sports feed. "
                "Install it with: pip install httpx"
            )
        self._sports = sports or ["nfl", "nba"]
        self._timeout = timeout
        self._max_retries = max_retries
        self._client: Optional[httpx.AsyncClient] = None
        self._cached_events: Dict[str, ExtendedLiveEvent] = {}

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def _fetch_with_retry(self, url: str) -> Optional[Any]:
        client = await self._get_client()

        for attempt in range(self._max_retries + 1):
            try:
                resp = await client.get(url)
                if resp.status_code == 429:
                    await asyncio.sleep(RETRY_DELAY * (attempt + 1))
                    continue
                resp.raise_for_status()
                return resp.json()
            except Exception:
                if attempt < self._max_retries:
                    await asyncio.sleep(RETRY_DELAY * (attempt + 1))

        return None

    async def _fetch_sport(self, sport: str) -> List[ExtendedLiveEvent]:
        """Fetch events for a single sport."""
        url = ESPN_SCOREBOARD_URLS.get(sport.lower())
        if not url:
            return []

        data = await self._fetch_with_retry(url)
        if not data:
            return []

        events: List[ExtendedLiveEvent] = []
        for event in data.get("events", []):
            parsed = _parse_espn_event(event, sport)
            if parsed:
                events.append(parsed)
                self._cached_events[parsed.event_id] = parsed

        return events

    async def live_events(
        self,
        now: Optional[datetime] = None,
    ) -> List[LiveEvent]:
        """Return currently live sports events.

        This fetches data from ESPN's public scoreboard API.
        """
        if now is None:
            now = datetime.now(timezone.utc)

        all_events: List[ExtendedLiveEvent] = []

        for sport in self._sports:
            events = await self._fetch_sport(sport)
            all_events.extend(events)

        live_only = [e for e in all_events if e.is_live]

        return [e.to_live_event() for e in live_only]

    async def all_events(
        self,
        now: Optional[datetime] = None,
    ) -> List[ExtendedLiveEvent]:
        """Return all events including pre-game and completed."""
        if now is None:
            now = datetime.now(timezone.utc)

        all_events: List[ExtendedLiveEvent] = []

        for sport in self._sports:
            events = await self._fetch_sport(sport)
            all_events.extend(events)

        return all_events

    def get_event(self, event_id: str) -> Optional[ExtendedLiveEvent]:
        """Get cached event by ID."""
        return self._cached_events.get(event_id)

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
