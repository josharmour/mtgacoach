"""Client-side card-facts cache and background fetcher.

The coach learns card lists in three places: the deck analysis path
(``standalone_deck._maybe_analyze_deck``), the deck library before a match
(``standalone_decks.collect_decks``), and opponent cards as they are revealed
(``gamestate_annotations``). Each of those hands grp ids to
:meth:`CardFactsClient.prefetch_grp_ids`, which resolves them against the local
card database and queues a rules-hash lookup against the server's
``/v1/card-facts/lookup`` endpoint (built by core).

Contracts this module must keep:

* Never blocks a decision. ``facts_for`` answers from memory or the disk cache
  and only *queues* anything it does not have; the network work happens on one
  background daemon thread. A card without a record simply has none.
* The coach plays exactly as today when the server is unreachable: failures are
  logged once at INFO (then at DEBUG while the outage continues) and retried
  later. Nothing raises out of the background thread.
* Cached records older than ``REFRESH_AFTER_S`` (30 days) are still served, but
  refreshed in the background.
* Hashes are computed with :func:`arenamcp.card_facts.hashing.rules_hash` over the card fields exactly as supplied, so client and server
  compiler agree as long as both read the same card text.

Only the standard library is used.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from arenamcp.card_facts.hashing import normalise
from arenamcp.card_facts.source_identity import legacy_lookup_hash

logger = logging.getLogger(__name__)

#: Where fetched records live on disk, one JSON envelope per rules hash.
CACHE_DIR = Path.home() / ".arenamcp" / "cache" / "card_facts"

LOOKUP_PATH = "/v1/card-facts/lookup"

#: Mirrors website/card_facts.py MAX_HASHES_PER_LOOKUP.
MAX_HASHES_PER_LOOKUP = 300

#: Cached records older than this are served but refreshed in the background.
REFRESH_AFTER_S = 30 * 86400.0

#: The server answered "missing": ask again after this long.
MISSING_RETRY_S = 10 * 60.0

#: Network or server failure: retry after this long.
FAILURE_RETRY_S = 5 * 60.0

#: Minimum spacing between lookup requests; the server rate-limits lookups to
#: one per second per owner (website/card_facts.py MIN_LOOKUP_INTERVAL_S).
MIN_SEND_INTERVAL_S = 1.1

REQUEST_TIMEOUT_S = 10.0

Fetcher = Callable[[str, bytes, dict[str, str]], tuple[int, str]]
Resolver = Callable[[int], dict[str, Any] | None]


_BRACE_RE = re.compile(r"\{([^{}]*)\}")
_NATIVE_GROUP_RE = re.compile(r"o([0-9]+|[WUBRGCSXYZTQEP])")


def _is_valid_hash(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _normalize_mana_token(inner: str) -> str:
    if not inner.startswith("o"):
        return "{" + inner + "}"
    if "/" in inner:
        return "{" + "/".join(part[1:] if part.startswith("o") else part for part in inner.split("/")) + "}"
    parts = _NATIVE_GROUP_RE.findall(inner)
    if "".join(f"o{p}" for p in parts) == inner and len(parts) > 1:
        return "".join("{" + p + "}" for p in parts)
    return "{" + inner[1:] + "}"


def _canonical_mana_cost(mana_cost: str) -> str:
    return _BRACE_RE.sub(lambda match: _normalize_mana_token(match.group(1)), mana_cost)


def _record_matches_card_identity(card: Any, record: dict[str, Any]) -> bool:
    """Verify an aliased canonical record matches a single-face card's printed identity."""
    if not isinstance(record, dict) or record.get("confidence") == "failed":
        return False
    rec_name = record.get("name")
    rec_type = record.get("type_line")
    rec_mana = record.get("mana_cost")
    if not (isinstance(rec_name, str) and isinstance(rec_type, str) and isinstance(rec_mana, str)):
        return False
    card_name = _field(card, "name")
    card_type = _field(card, "type_line")
    card_mana = _field(card, "mana_cost")
    if not card_name.strip() or not card_type.strip() or "//" in rec_name or "//" in rec_type:
        return False
    if normalise(rec_name) != normalise(card_name) or normalise(rec_type) != normalise(card_type):
        return False
    norm_rec_mana = normalise(rec_mana)
    return norm_rec_mana in (normalise(card_mana), normalise(_canonical_mana_cost(card_mana)))


def _field(card: Any, key: str) -> str:
    """Read *key* off a card dict or CardInfo, tolerating either shape."""
    if isinstance(card, dict):
        value = card.get(key, "")
    else:
        value = getattr(card, key, "")
    return value if isinstance(value, str) else ""


def hash_for_card(card: Any) -> str | None:
    """Return the legacy hash only for supported complete single-face input.

    Known legacy native presentation retains its exact raw-text lookup hash;
    unsupported/malformed or linked-face representations return None.
    Fields are passed through exactly as supplied: the hash is only stable if
    the client and the server compiler read the same card text.
    """
    return legacy_lookup_hash(card)


def _default_resolver(grp_id: int) -> dict[str, Any] | None:
    """Resolve a grp id through the coach's local card database."""
    try:
        from arenamcp.match_context import _local_card

        # Rolling epoch, same convention as match_context's own callers: a
        # fixed epoch would latch an Unknown result forever when the local
        # card database finishes loading after the first resolution.
        return _local_card(grp_id, int(time.monotonic() // 30))
    except Exception as error:  # pragma: no cover - defensive: never raise here
        logger.debug("card facts resolver failed for grp %s: %s", grp_id, error)
        return None


def _default_opener(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, str]:
    """POST *body* to *url* and return ``(status, text)``; never raises."""
    req_headers = dict(headers)
    req_headers.setdefault("User-Agent", "mtgacoach/unknown (unknown)")
    request = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:
            return int(response.status), response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        try:
            text = error.read().decode("utf-8", "replace")
        except Exception:
            text = ""
        return int(error.code), text
    except Exception as error:
        logger.debug("card facts lookup transport error: %s", error)
        return 0, f"{type(error).__name__}: {error}"


def _license_key() -> str:
    try:
        from arenamcp.settings import get_settings

        value = get_settings().get("license_key", "")
        return value if isinstance(value, str) else ""
    except Exception:
        return ""


def _website_base() -> str:
    try:
        from arenamcp.subscription import WEBSITE_BASE

        return str(WEBSITE_BASE).rstrip("/")
    except Exception:
        return "https://mtgacoach.com"


class CardFactsClient:
    """Memory + disk cache in front of the server's card-facts lookup."""

    def __init__(
        self,
        *,
        license_key: str = "",
        base_url: str | None = None,
        opener: Fetcher | None = None,
        resolver: Resolver | None = None,
        cache_dir: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._license_key = license_key
        self._base_url = base_url
        self._opener = opener or _default_opener
        self._resolver = resolver or _default_resolver
        self._cache_dir = Path(cache_dir) if cache_dir is not None else CACHE_DIR
        self._clock = clock
        self._lock = threading.Lock()
        self._wake = threading.Condition(self._lock)
        # hash -> (record, fetched_at)
        self._memory: dict[str, tuple[dict[str, Any], float]] = {}
        # requested native hash -> verified canonical record rules_hash
        self._memory_aliases: dict[str, str] = {}
        # hash -> earliest time the next lookup attempt may run
        self._want_fetch: dict[str, float] = {}
        # grp ids awaiting resolution; dict used as an ordered set
        self._want_resolve: dict[int, None] = {}
        # hashes sent to the server in the batch currently in flight
        self._in_flight: list[str] = []
        self._failing = False
        self._worker: threading.Thread | None = None
        self._next_send_monotonic = 0.0

    # ------------------------------------------------------------------ API

    def facts_for(self, cards: Any) -> dict[str, dict[str, Any]]:
        """Records for *cards* from memory or disk; the rest queue for one fetch.

        Returns ``{rules_hash: record}`` for every card that already has a
        record. Cards without one are queued for a single background batch
        lookup and simply have no record yet — this call never waits on the
        network.
        """
        now = self._clock()
        results: dict[str, dict[str, Any]] = {}
        wanted: list[str] = []
        seen: set[str] = set()
        for card in cards or []:
            digest = hash_for_card(card)
            if not digest or digest in seen:
                continue
            seen.add(digest)
            record = self._cached(digest, now)
            if record is not None and self._record_valid_for_card(digest, card, record):
                results[digest] = record
            else:
                wanted.append(digest)
        if wanted:
            self.queue_hashes(wanted)
        return results

    def _record_valid_for_card(self, digest: str, card: Any, record: dict[str, Any]) -> bool:
        """Accept exact records, legacy hashless test records, or verified canonical aliases."""
        rec_hash = record.get("rules_hash")
        if rec_hash is None or rec_hash == digest:
            return True
        if not _is_valid_hash(rec_hash):
            return False
        with self._lock:
            alias_for = self._memory_aliases.get(digest)
        return alias_for == rec_hash and _record_matches_card_identity(card, record)

    def fresh_memory_facts(self, cards: Any) -> dict[str, dict[str, Any]]:
        """Read prefetched records without disk I/O, refreshes, or background work."""
        now = self._clock()
        card_by_digest: dict[str, Any] = {}
        for card in cards or []:
            digest = hash_for_card(card)
            if digest and digest not in card_by_digest:
                card_by_digest[digest] = card
        results = {}
        with self._lock:
            for digest, card in card_by_digest.items():
                entry = self._memory.get(digest)
                if entry is None:
                    continue
                record, fetched_at = entry
                if type(fetched_at) not in (int, float) or not 0 <= now - fetched_at <= REFRESH_AFTER_S:
                    continue
                if not isinstance(record, dict):
                    continue
                rec_hash = record.get("rules_hash")
                if rec_hash == digest or (
                    _is_valid_hash(rec_hash)
                    and self._memory_aliases.get(digest) == rec_hash
                    and _record_matches_card_identity(card, record)
                ):
                    results[digest] = record
        return results

    def warm_memory_from_disk(self, cards: Any, *, alt_hashes: Iterable[str] = ()) -> int:
        """Load already-cached disk records into memory without queuing network fetches."""
        now = self._clock()
        card_by_digest: dict[str, Any] = {}
        for card in cards or []:
            digest = hash_for_card(card)
            if digest and digest not in card_by_digest:
                card_by_digest[digest] = card
        digests = set(card_by_digest)
        digests.update(h for h in (alt_hashes or ()) if _is_valid_hash(h))
        if not digests:
            return 0
        with self._lock:
            missing = [
                d
                for d in digests
                if (entry := self._memory.get(d)) is None
                or type(entry[1]) not in (int, float)
                or not 0 <= now - entry[1] <= REFRESH_AFTER_S
            ]
        missing_set = set(missing)
        loaded_digests: set[str] = set()
        for digest in missing:
            disk_entry = self._read_disk(digest)
            if disk_entry is None:
                continue
            record, fetched_at = disk_entry
            if (
                type(fetched_at) not in (int, float)
                or not 0 <= now - fetched_at <= REFRESH_AFTER_S
                or not isinstance(record, dict)
            ):
                continue
            rec_hash = record.get("rules_hash")
            alias_target: str | None = None
            if rec_hash != digest:
                card = card_by_digest.get(digest)
                if (
                    card is None
                    or not _is_valid_hash(rec_hash)
                    or self._disk_alias_for(digest) != rec_hash
                    or not _record_matches_card_identity(card, record)
                ):
                    continue
                alias_target = rec_hash
            with self._lock:
                existing = self._memory.get(digest)
                if existing is None or type(existing[1]) not in (int, float) or fetched_at > existing[1]:
                    self._memory[digest] = (record, fetched_at)
                    if alias_target is not None:
                        self._memory_aliases[digest] = alias_target
                    else:
                        self._memory_aliases.pop(digest, None)
                    loaded_digests.add(digest)
                if alias_target is not None:
                    canon_existing = self._memory.get(alias_target)
                    if (
                        canon_existing is None
                        or type(canon_existing[1]) not in (int, float)
                        or fetched_at > canon_existing[1]
                    ):
                        self._memory[alias_target] = (record, fetched_at)
                        self._memory_aliases.pop(alias_target, None)
                        if alias_target in missing_set:
                            loaded_digests.add(alias_target)
        return len(loaded_digests)

    def prefetch_grp_ids(self, grp_ids: Any) -> None:
        """Queue grp ids for background resolution and lookup. Never blocks."""
        ids = [gid for gid in (grp_ids or []) if isinstance(gid, int)]
        if not ids:
            return
        with self._wake:
            for gid in ids:
                self._want_resolve.setdefault(gid, None)
            self._ensure_worker_locked()
            self._wake.notify()

    def queue_hashes(self, hashes: Any) -> None:
        """Queue rules hashes for one background batch lookup. Never blocks."""
        wanted = [digest for digest in (hashes or []) if isinstance(digest, str)]
        if not wanted:
            return
        now = self._clock()
        with self._wake:
            for digest in wanted:
                if digest in self._in_flight:
                    # A lookup covering this hash is already on the wire;
                    # queueing it again at ``now`` would cancel the failure/
                    # missing backoff when that request settles.
                    continue
                scheduled = self._want_fetch.get(digest)
                # Respect a pending retry schedule (failure/missing backoff);
                # only pull work forward when nothing is scheduled or the
                # schedule is already overdue.
                if scheduled is None or scheduled <= now:
                    self._want_fetch[digest] = now
            self._ensure_worker_locked()
            self._wake.notify()

    # -------------------------------------------------------------- caching

    def _cached(self, digest: str, now: float) -> dict[str, Any] | None:
        """Return the record for *digest*, queueing a refresh when stale."""
        with self._lock:
            entry = self._memory.get(digest)
            record = entry[0] if entry is not None else None
            stale = entry is not None and now - entry[1] > REFRESH_AFTER_S
            if record is not None and not stale:
                return record
            disk_entry = self._read_disk(digest)
            if disk_entry is not None:
                record, fetched_at = disk_entry
                rec_hash = record.get("rules_hash") if isinstance(record, dict) else None
                if rec_hash is not None and rec_hash != digest:
                    alias_for = self._disk_alias_for(digest) if _is_valid_hash(rec_hash) else None
                    if alias_for != rec_hash:
                        return None
                    stale = now - fetched_at > REFRESH_AFTER_S
                    self._memory[digest] = (record, fetched_at)
                    self._memory_aliases[digest] = alias_for
                    canon_existing = self._memory.get(alias_for)
                    if (
                        canon_existing is None
                        or type(canon_existing[1]) not in (int, float)
                        or fetched_at > canon_existing[1]
                    ):
                        self._memory[alias_for] = (record, fetched_at)
                        self._memory_aliases.pop(alias_for, None)
                else:
                    stale = now - fetched_at > REFRESH_AFTER_S
                    self._memory[digest] = (record, fetched_at)
                    self._memory_aliases.pop(digest, None)
            elif record is None:
                return None
            if stale and digest not in self._want_fetch and digest not in self._in_flight:
                self._want_fetch[digest] = now
                self._ensure_worker_locked()
                self._wake.notify()
            return record

    def _envelope_path(self, digest: str) -> Path:
        return self._cache_dir / f"{digest}.json"

    def _disk_alias_for(self, digest: str) -> str | None:
        path = self._envelope_path(digest)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            alias_for = payload.get("alias_for")
            if _is_valid_hash(alias_for):
                return alias_for
        except Exception:
            pass
        return None

    def _read_disk(self, digest: str) -> tuple[dict[str, Any], float] | None:
        path = self._envelope_path(digest)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            record = payload["record"]
            fetched_at = float(payload["fetched_at"])
            if isinstance(record, dict):
                return record, fetched_at
        except FileNotFoundError:
            pass
        except Exception as error:
            logger.debug("card facts cache read failed for %s: %s", digest[:12], error)
        return None

    def _write_envelope(self, digest: str, envelope: dict[str, Any]) -> None:
        path = self._envelope_path(digest)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{threading.get_ident()}.json.tmp")
            tmp.write_text(json.dumps(envelope), encoding="utf-8")
            tmp.replace(path)
        except OSError as error:
            logger.debug("card facts cache write failed for %s: %s", digest[:12], error)

    def _store(self, digest: str, record: dict[str, Any]) -> None:
        now = self._clock()
        rec_hash = record.get("rules_hash") if isinstance(record, dict) else None
        alias_for = rec_hash if _is_valid_hash(rec_hash) and rec_hash != digest else None
        envelope: dict[str, Any] = {"fetched_at": now, "record": record}
        if alias_for is not None:
            envelope["alias_for"] = alias_for
        self._write_envelope(digest, envelope)
        if alias_for is not None:
            self._write_envelope(alias_for, {"fetched_at": now, "record": record})
        with self._lock:
            self._memory[digest] = (record, now)
            if alias_for is not None:
                self._memory_aliases[digest] = alias_for
                canon_existing = self._memory.get(alias_for)
                if (
                    canon_existing is None
                    or type(canon_existing[1]) not in (int, float)
                    or now >= canon_existing[1]
                ):
                    self._memory[alias_for] = (record, now)
                    self._memory_aliases.pop(alias_for, None)
            else:
                self._memory_aliases.pop(digest, None)

    # --------------------------------------------------------------- worker

    def _ensure_worker_locked(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(
            target=self._run_worker,
            name="card-facts-fetch",
            daemon=True,
        )
        self._worker.start()

    def _run_worker(self) -> None:
        while True:
            batch: list[str] = []
            grp_ids: list[int] = []
            with self._wake:
                now = self._clock()
                due = sorted(digest for digest, at in self._want_fetch.items() if at <= now)
                if due:
                    delay = self._next_send_monotonic - time.monotonic()
                    if delay > 0:
                        # Pace requests so we stay under the server's one-per-
                        # second quota; wait() releases the lock while sleeping.
                        self._wake.wait(min(delay + 0.01, 5.0))
                        continue
                    batch = due[:MAX_HASHES_PER_LOOKUP]
                    for digest in batch:
                        del self._want_fetch[digest]
                    self._next_send_monotonic = time.monotonic() + MIN_SEND_INTERVAL_S
                else:
                    grp_ids = list(self._want_resolve)
                    self._want_resolve.clear()
                    if not grp_ids:
                        # Idle wait; new work arrives via notify().
                        self._wake.wait(30.0)
                        continue
            if grp_ids:
                self._resolve_and_queue(grp_ids)
            if batch:
                self._fetch(batch)

    def _resolve_and_queue(self, grp_ids: list[int]) -> None:
        """Resolve grp ids to cards outside the lock, then queue their hashes."""
        wanted: list[str] = []
        for gid in grp_ids:
            try:
                card = self._resolver(gid)
            except Exception as error:  # defensive: resolver is pluggable
                logger.debug("card facts resolver raised for grp %s: %s", gid, error)
                card = None
            digest = hash_for_card(card) if card else None
            if not digest:
                continue
            cached = self._cached(digest, self._clock())
            if cached is not None and self._record_valid_for_card(digest, card, cached):
                # Already cached fresh (a stale copy gets its refresh queued
                # by _cached): warm prefetch must not refetch it.
                continue
            wanted.append(digest)
        if wanted:
            self.queue_hashes(wanted)

    def _fetch(self, hashes: list[str]) -> None:
        """One lookup request for *hashes*; requeues on failure or missing."""
        headers = {"Content-Type": "application/json"}
        try:
            from arenamcp.client_metadata import get_client_headers

            headers.update(get_client_headers())
        except Exception:
            headers.setdefault("User-Agent", "mtgacoach/unknown (unknown)")
        key = self._license_key or _license_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        url = (self._base_url or _website_base()).rstrip("/") + LOOKUP_PATH
        body = json.dumps({"hashes": hashes}).encode("utf-8")
        with self._wake:
            self._in_flight = list(hashes)
        try:
            status, text = self._opener(url, body, headers)
        except Exception as error:  # defensive: openers are pluggable
            status, text = 0, f"{type(error).__name__}: {error}"
        try:
            found: dict[str, Any] | None = None
            if status == 200:
                try:
                    payload = json.loads(text)
                    candidate = payload.get("found")
                    if isinstance(candidate, dict):
                        found = candidate
                except Exception as error:
                    logger.debug("card facts lookup response unreadable: %s", error)
                    found = None
            if found is None:
                self._on_failure(status, text)
                return
            missing_retry_at = self._clock() + MISSING_RETRY_S
            stored: list[str] = []
            for digest in hashes:
                record = found.get(digest)
                if isinstance(record, dict):
                    self._store(digest, record)
                    stored.append(digest)
                else:
                    # Missing (or an unexpected shape): ask again later. The
                    # attempt just happened, so its deadline replaces any older
                    # schedule instead of merging with it.
                    with self._wake:
                        self._want_fetch[digest] = missing_retry_at
                        self._wake.notify()
            if stored:
                with self._wake:
                    if self._failing:
                        self._failing = False
                        logger.info(
                            "card facts lookup recovered (%d record(s) cached)",
                            len(stored),
                        )
        finally:
            # The batch has settled one way or another (success stored above,
            # failure requeued by _on_failure, missing rescheduled outright).
            # Leaving hashes here would make queue_hashes and _cached believe
            # a request is still on the wire, so a record that later aged past
            # REFRESH_AFTER_S could never have its background refresh queued
            # and the client would stop calling the server after its first
            # success (review round 2 cold-success-then-aged-refresh repro).
            # Deadlines were set outright by the handlers above, so clearing
            # here preserves them.
            with self._wake:
                self._in_flight.clear()

    def _on_failure(self, status: int, text: str) -> None:
        """Log the first failure at INFO, repeats at DEBUG; retry later."""
        retry_at = self._clock() + FAILURE_RETRY_S
        with self._wake:
            first = not self._failing
            self._failing = True
            self._wake.notify()
        detail = (text or "").strip().replace("\n", " ")[:200]
        if first:
            logger.info(
                "card facts lookup unavailable (status %s); coach continues "
                "without card facts and will retry: %s",
                status or "network-error",
                detail,
            )
        else:
            logger.debug("card facts lookup still failing (status %s): %s", status, detail)
        # Requeue everything that was in flight for this batch. An attempt
        # just failed, so its backoff deadline replaces any schedule queued
        # while the request was airborne rather than merging with it.
        with self._wake:
            for digest in self._in_flight:
                self._want_fetch[digest] = retry_at
            self._in_flight.clear()
            self._wake.notify()


# ------------------------------------------------------------ shared client

_shared: CardFactsClient | None = None
_shared_lock = threading.Lock()


def shared_client() -> CardFactsClient:
    """Process-wide client used by the coach hooks."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = CardFactsClient()
        return _shared


def facts_for(cards: Any, *, memory_only: bool = False) -> dict[str, dict[str, Any]]:
    """Look up card records. Memory-only reads never initiate I/O or refreshes."""
    client = shared_client()
    return client.fresh_memory_facts(cards) if memory_only else client.facts_for(cards)


def warm_memory_from_disk(cards: Any, *, alt_hashes: Iterable[str] = ()) -> int:
    """Load already-cached local card-facts records into memory without I/O queuing."""
    return shared_client().warm_memory_from_disk(cards, alt_hashes=alt_hashes)


def prefetch_grp_ids(grp_ids: Any) -> None:
    """See :meth:`CardFactsClient.prefetch_grp_ids`."""
    shared_client().prefetch_grp_ids(grp_ids)
