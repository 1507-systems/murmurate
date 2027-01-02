"""
scheduler.py — Main scheduler orchestrating persona sessions through transports and plugins.

The Scheduler is the central coordination point for Murmurate:
  1. It picks a persona and plugin for each session using weighted/random selection.
  2. It enforces rate limits per domain and realistic inter-session timing.
  3. It delegates execution to the appropriate transport (HTTP or Browser).
  4. It feeds browse results back into the topic evolution pipeline.
  5. It persists session state to the database for observability and replay.

Design notes:
  - run() is the main async loop; call stop() from a signal handler to exit cleanly.
  - reload() is designed for SIGHUP — swap config/personas without restarting.
  - All transport and DB dependencies are injected so the scheduler is testable
    with mocks; no concrete imports of transports or DB are required here.
"""

import asyncio
import logging
import random
import socket
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from murmurate.config import MurmurateConfig
from murmurate.database import StateDB
from murmurate.models import BrowsingSession, SessionResult, TransportType
from murmurate.persona.engine import PersonaEngine
from murmurate.persona.evolution import evolve_topic_tree, extract_subtopics
from murmurate.plugins.registry import PluginRegistry
from murmurate.scheduler.rate_limiter import RateLimiter
from murmurate.scheduler.timing import TimingModel
from murmurate.transport.http import BlockedError

# TYPE_CHECKING guard keeps the import cost to zero when running without the API
if TYPE_CHECKING:
    from murmurate.api.events import EventBus

logger = logging.getLogger(__name__)

# Absolute ceiling on session starts in any rolling hour. Configuration can only
# lower it, never raise it.
HARD_MAX_SESSIONS_PER_HOUR = 8
_WINDOW_S = 3600.0
# Longest single sleep, so stop() stays responsive during long waits.
_MAX_SLEEP_S = 60.0
# How long a site is left alone after it answers with a block page. Doubles on
# each consecutive block, up to the maximum.
_BLOCK_COOLDOWN_BASE_S = 6 * 3600.0
_BLOCK_COOLDOWN_MAX_S = 24 * 3600.0


class Scheduler:
    """Orchestrates browsing sessions with realistic timing.

    The scheduler owns the main run-loop and delegates to pluggable components:
      - TimingModel: when to fire the next session
      - PersonaEngine: which topic branch / queries to use
      - PluginRegistry: which site plugin to execute
      - RateLimiter: per-domain throttling
      - HttpTransport / BrowserTransport: network layer
      - StateDB: persistence

    All dependencies are constructor-injected so unit tests can mock any layer.
    """

    def __init__(
        self,
        config: MurmurateConfig,
        personas: list,              # list[PersonaState]
        registry: PluginRegistry,
        http_transport,              # HttpTransport
        browser_transport,           # BrowserTransport | None
        db: StateDB,
        timing: TimingModel,
        rate_limiter: RateLimiter,
        persona_engine: PersonaEngine | None = None,
        event_bus: "EventBus | None" = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._personas = personas
        self._registry = registry
        self._http = http_transport
        self._browser = browser_transport
        self._db = db
        self._timing = timing
        self._rate_limiter = rate_limiter
        # Allow injection for testing; fall back to a default instance
        self._engine = persona_engine or PersonaEngine()
        self._running = False
        # Set by stop() before or during a run() call; checked at loop entry
        self._stop_requested = False
        # Used in SessionResult.machine_id to identify which host ran the session
        self._machine_id = socket.gethostname()
        # Optional — if set, session lifecycle events are broadcast over SSE
        self._event_bus = event_bus
        # Monotonic clock (injectable for tests) used for the hourly cap and
        # the per-domain block cool-off.
        self._clock = clock
        # Start times (clock seconds) of recent sessions, for the hourly cap
        self._session_starts: deque[float] = deque()
        # Whether _session_starts has been seeded from the state database
        self._starts_seeded = False
        # domain -> clock time until which it must not be contacted
        self._domain_blocked_until: dict[str, float] = {}
        # domain -> consecutive block count (drives the doubling cool-off)
        self._domain_block_count: dict[str, int] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def run(self, max_sessions: int | None = None) -> list[SessionResult]:
        """Main scheduling loop.

        Continuously picks a persona + plugin, waits the appropriate delay,
        executes the session, and records the result. Exits when:
          - max_sessions session attempts have been made (if set), or
          - stop() is called from outside.

        An "attempt" is counted each time we reach the session execution step
        (after persona/plugin selection), regardless of whether the session
        succeeds or fails. Skipped iterations (quiet hours, no plugins, rate
        limited) do not count as attempts.

        Args:
            max_sessions: If given, stop after this many session attempts.
                          If None, run until stop() is called.

        Returns:
            List of SessionResult for each successfully completed session.
        """
        # Activate the running state. If stop() was called before run() starts,
        # _stop_requested will be True and the while-condition exits immediately.
        # We do NOT reset _stop_requested here — a pre-run stop() must be honoured.
        self._running = True
        await self._seed_session_starts()

        results: list[SessionResult] = []
        session_count = 0   # Counts attempts, not just successes

        while self._running and not self._stop_requested:
            # Respect the max_sessions ceiling
            if max_sessions is not None and session_count >= max_sessions:
                break

            # Ask the timing model how long to wait
            now = datetime.now(UTC)
            delay = self._timing.next_delay(now)

            if delay == float("inf"):
                # Quiet hours — check again in 5 minutes instead of busy-waiting
                await asyncio.sleep(300)
                continue

            if delay > 0:
                # Wait the FULL delay, in slices of at most 60 s so that stop()
                # stays responsive. (Capping the delay itself at 60 s would
                # turn a multi-minute wait into one minute and multiply the
                # session rate.)
                await self._sleep_interruptible(delay)

            # Check again after sleeping — stop() may have been called while we waited
            if not self._running or self._stop_requested:
                break

            # --- Pick persona (uniform random; could be weighted in future) ---
            persona = random.choice(self._personas)

            # --- Pick plugin ---
            plugins = [
                p for p in self._registry.get_enabled() if not self._plugin_cooling_off(p)
            ]
            if not plugins:
                logger.warning("No enabled plugins available; sleeping 60 s")
                await asyncio.sleep(60)
                continue
            plugin = random.choice(plugins)

            # --- Rate-limit check: skip this tick if any domain is throttled ---
            rate_limited = False
            for domain in plugin.domains:
                if not await self._rate_limiter.can_request(domain, plugin.rate_limit_rpm):
                    logger.debug("Rate limited for %s, skipping session", domain)
                    rate_limited = True
                    break
            if rate_limited:
                continue

            # --- Hard hourly cap: wait until a slot opens in the rolling hour ---
            await self._wait_for_session_slot()
            if not self._running or self._stop_requested:
                break

            # --- Choose transport based on plugin preference and config ratio ---
            transport_type = self._select_transport(plugin.preferred_transport)
            transport = (
                self._browser
                if transport_type == TransportType.BROWSER and self._browser
                else self._http
            )

            # --- Build session context (selects topic branch, generates queries) ---
            context = self._engine.build_session_context(persona)

            session = BrowsingSession(
                session_id=context.session_id,
                persona_name=persona.name,
                plugin_name=plugin.name,
                context=context,
                transport_type=transport_type,
                estimated_duration_s=random.randint(30, 180),
                scheduled_at=datetime.now(UTC).isoformat(),
            )

            # --- Execute the session ---
            try:
                # Log session start — DB signature: (session_id, persona, plugin, transport, machine)
                # The insert itself enforces the hourly cap atomically against
                # the shared state database (another process may have taken
                # the last slot since the check above).
                started = await self._db.log_session_start(
                    session.session_id,
                    persona.name,
                    plugin.name,
                    transport_type.value,
                    self._machine_id,
                    max_in_window=self._hourly_cap(),
                    window_seconds=_WINDOW_S,
                )
                if started is False:
                    logger.info("Hourly session cap reached in the state database; not starting")
                    if self._session_starts:
                        self._session_starts.pop()
                    continue

                # Notify SSE clients that a new session has begun
                if self._event_bus:
                    self._event_bus.broadcast("session_started", {
                        "session_id": session.session_id,
                        "persona_name": persona.name,
                        "plugin_name": plugin.name,
                        "transport_type": transport_type.value,
                    })

                # Record rate-limit token for each domain before we go out
                for domain in plugin.domains:
                    await self._rate_limiter.record(domain)

                # Phase 1: search — returns a list of SearchResult
                search_results = await plugin.execute_search(context, transport)

                # Phase 2: browse — visit the top few results and collect actions
                actions = []
                for sr in search_results[:3]:   # Browse up to 3 results per session
                    if self._host_cooling_off(sr.url):
                        logger.info("Skipping %s: its site is cooling off", sr.url)
                        continue
                    try:
                        action = await plugin.browse_result(sr, context, transport)
                        actions.append(action)
                    # Plugin code boundary: any failure browsing one result is non-fatal —
                    # log and continue with the remaining results.
                    except BlockedError as blocked:
                        if self._is_plugin_host(plugin, blocked.url):
                            # The plugin's own site blocked us: end the session
                            # and start the site cool-off.
                            raise
                        # A third-party result site blocked us. Leave that site
                        # alone, skip this result and keep the plugin running.
                        self._note_blocked(plugin, blocked)
                        continue
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Failed browsing %s: %s", sr.url, exc)

                # --- Assemble the session result ---
                result = SessionResult(
                    session_id=session.session_id,
                    persona_name=persona.name,
                    plugin_name=plugin.name,
                    transport_type=transport_type,
                    queries_executed=len(context.queries),
                    results_browsed=len(actions),
                    total_duration_s=0.0,   # Intentionally unmeasured — per-session wall-clock timing not yet implemented
                    new_subtopics=[],
                    errors=[],
                    completed_at=datetime.now(UTC).isoformat(),
                    machine_id=self._machine_id,
                )

                # --- Topic evolution: feed content snippets back into the tree ---
                all_snippets: list[str] = []
                for action in actions:
                    all_snippets.extend(action.content_snippets)

                if all_snippets:
                    new_topics = extract_subtopics(
                        parent_topic=context.topic_branch.topic,
                        content_snippets=all_snippets,
                        max_topics=3,
                        drift_rate=self._config.persona.drift_rate,
                    )
                    result.new_subtopics = new_topics
                    # Mutate the persona's topic tree in-place with discovered topics
                    evolve_topic_tree(
                        context.topic_branch,
                        new_topics,
                        max_depth=self._config.persona.max_tree_depth,
                    )

                # Persist completion — DB signature: (session_id, queries, browsed, duration)
                await self._db.log_session_complete(
                    session.session_id,
                    result.queries_executed,
                    result.results_browsed,
                    result.total_duration_s,
                )
                self._registry.record_success(plugin.name)
                for domain in plugin.domains:
                    self._domain_block_count.pop(domain, None)
                results.append(result)

                logger.info(
                    "Session %s complete: plugin=%s persona=%s browsed=%d new_topics=%d",
                    session.session_id[:8],
                    plugin.name,
                    persona.name,
                    result.results_browsed,
                    len(result.new_subtopics),
                )

                # Notify SSE clients that the session completed successfully
                if self._event_bus:
                    self._event_bus.broadcast("session_completed", {
                        "session_id": result.session_id,
                        "persona_name": result.persona_name,
                        "plugin_name": result.plugin_name,
                        "transport_type": result.transport_type.value,
                        "queries_executed": result.queries_executed,
                        "results_browsed": result.results_browsed,
                        "new_subtopics": result.new_subtopics,
                        "completed_at": result.completed_at,
                    })

            except Exception as exc:
                if isinstance(exc, BlockedError):
                    self._note_blocked(plugin, exc)
                logger.exception("Session %s failed", session.session_id[:8])
                await self._db.log_session_failed(session.session_id, str(exc))
                self._registry.record_failure(plugin.name)

                # Notify SSE clients of the failure
                if self._event_bus:
                    self._event_bus.broadcast("session_failed", {
                        "session_id": session.session_id,
                        "persona_name": persona.name,
                        "plugin_name": plugin.name,
                        "error": str(exc),
                    })

            # Count this as an attempt regardless of success/failure so that
            # max_sessions acts as a hard ceiling on total execution attempts.
            session_count += 1

            # --- Burst check: if True, next loop iteration fires with ~zero delay ---
            # The timing model handles this by returning a very small value on the
            # next next_delay() call (via burst_probability in SchedulerConfig).
            # We don't need to do anything special here; leaving the comment for clarity.

        self._running = False
        return results

    def stop(self) -> None:
        """Signal the scheduler to stop after the current session completes.

        Safe to call from a signal handler or from another coroutine, or even
        before run() is called to prevent it from executing at all. The run()
        loop checks _stop_requested at the top of every iteration so it exits
        cleanly without interrupting an in-progress session.
        """
        self._running = False
        self._stop_requested = True

    def reload(self, config: MurmurateConfig, personas: list) -> None:
        """Hot-reload config and personas without restarting the scheduler.

        Intended for SIGHUP handling. The new config takes effect on the next
        iteration of the run loop. In-flight sessions are not affected.
        """
        self._config = config
        self._personas = personas
        # Rebuild timing model so new scheduler settings are applied immediately
        self._timing = TimingModel(config.scheduler)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _sleep_interruptible(self, seconds: float) -> None:
        """Sleep for *seconds* in slices of at most 60 s, exiting early on stop()."""
        remaining = seconds
        while remaining > 0 and self._running and not self._stop_requested:
            chunk = min(remaining, _MAX_SLEEP_S)
            await asyncio.sleep(chunk)
            remaining -= chunk

    def _hourly_cap(self) -> int:
        """Effective sessions-per-hour cap: the configured maximum, never above the hard cap."""
        configured = self._config.scheduler.sessions_per_hour_max
        return max(1, min(int(configured), HARD_MAX_SESSIONS_PER_HOUR))

    async def _wait_for_session_slot(self) -> None:
        """Block until fewer than the hourly cap of sessions started in the last hour,
        then record this session's start.

        This is a hard limit that does not depend on the timing model, so a
        timing bug, a burst, or a restart of the loop cannot exceed it.
        """
        cap = self._hourly_cap()
        while self._running and not self._stop_requested:
            now = self._clock()
            while self._session_starts and now - self._session_starts[0] >= _WINDOW_S:
                self._session_starts.popleft()
            # Count from the state database too, on every pass: another
            # process sharing the same database may have started sessions
            # that this process's in-memory record does not know about.
            db_ages = await self._db.get_recent_session_ages(_WINDOW_S)
            db_starts = sorted(now - float(a) for a in db_ages)
            mem_starts = list(self._session_starts)
            counted = db_starts if len(db_starts) > len(mem_starts) else mem_starts
            if len(counted) < cap:
                self._session_starts.append(now)
                return
            wait = _WINDOW_S - (now - counted[0])
            logger.info("Hourly session cap (%d) reached; waiting %.0f s", cap, wait)
            await self._sleep_interruptible(max(wait, 1.0))

    @staticmethod
    def _host_of(url: str) -> str:
        """Lower-cased host name of *url* ('' if it cannot be parsed)."""
        try:
            return (urlsplit(url).hostname or "").lower()
        except ValueError:
            return ""

    @classmethod
    def _host_matches(cls, host: str, domain: str) -> bool:
        domain = domain.lower()
        return bool(host) and (host == domain or host.endswith("." + domain))

    def _is_plugin_host(self, plugin, url: str) -> bool:
        """True if *url* is on one of the plugin's own domains (or an unparseable URL)."""
        host = self._host_of(url)
        if not host:
            return True
        return any(self._host_matches(host, d) for d in plugin.domains)

    def _host_cooling_off(self, url: str) -> bool:
        """True if the host of *url* (or a parent domain of it) is in a block cool-off."""
        host = self._host_of(url)
        if not host:
            return False
        now = self._clock()
        return any(
            until > now and self._host_matches(host, domain)
            for domain, until in self._domain_blocked_until.items()
        )

    def _plugin_cooling_off(self, plugin) -> bool:
        """True if any of the plugin's domains is in its post-block cool-off."""
        now = self._clock()
        return any(self._domain_blocked_until.get(d, 0.0) > now for d in plugin.domains)

    def _start_cooloff(self, domain: str) -> None:
        now = self._clock()
        count = self._domain_block_count.get(domain, 0) + 1
        self._domain_block_count[domain] = count
        cooldown = min(_BLOCK_COOLDOWN_BASE_S * (2 ** (count - 1)), _BLOCK_COOLDOWN_MAX_S)
        self._domain_blocked_until[domain] = now + cooldown

    def _note_blocked(self, plugin, exc: BlockedError) -> None:
        """Start (or extend) the cool-off for the site that actually blocked us.

        If the blocking URL is on one of the plugin's own domains, every domain
        of the plugin cools off. If it is a third-party site (a search result),
        only that host cools off and the plugin is left running.
        """
        if self._is_plugin_host(plugin, exc.url):
            cooled = list(plugin.domains)
        else:
            cooled = [self._host_of(exc.url)]
        for domain in cooled:
            self._start_cooloff(domain)
        logger.warning(
            "Block page from %s (status %s); leaving %s alone for a cool-off period",
            exc.url, exc.status, ", ".join(cooled),
        )

    async def _seed_session_starts(self) -> None:
        """Load sessions that started in the last hour from the state database.

        The daemon is restarted automatically after a crash; without this the
        hourly cap would start from zero on every restart.
        """
        if self._starts_seeded:
            return
        self._starts_seeded = True
        ages = await self._db.get_recent_session_ages(_WINDOW_S)
        now = self._clock()
        seeded = sorted(now - float(a) for a in ages)
        self._session_starts.extendleft(reversed(seeded))
        self._session_starts = deque(sorted(self._session_starts))

    def _select_transport(self, preferred: TransportType) -> TransportType:
        """Choose a transport based on plugin preference and configured ratio.

        Decision logic:
          - BROWSER preference → BROWSER if available, else HTTP fallback
          - HTTP preference → always HTTP
          - EITHER → probabilistic split using config.transport.browser_ratio;
                     browser branch falls back to HTTP if not available

        Args:
            preferred: The plugin's stated transport preference.

        Returns:
            The resolved TransportType for this session.
        """
        if preferred == TransportType.HTTP:
            return TransportType.HTTP

        if preferred == TransportType.BROWSER:
            return TransportType.BROWSER if self._browser else TransportType.HTTP

        # EITHER — pick based on configured browser_ratio
        # browser_ratio is the fraction of sessions that should use Playwright;
        # use random.random() < browser_ratio to decide "use browser?"
        use_browser = random.random() < self._config.transport.browser_ratio
        if use_browser and self._browser:
            return TransportType.BROWSER
        return TransportType.HTTP
