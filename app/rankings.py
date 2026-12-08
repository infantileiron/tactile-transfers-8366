"""Process-local registry of immutable ranking views per publication generation.

The database ``live`` singleton already switches generation atomically inside the
publish transaction.  This registry adds the derived ranking layer: a complete
:class:`~app.domain.ranking.RankingView` is built once per generation and then
treated as immutable.  Queries pin one view for their whole evaluation, so
concurrent readers either see the entire previous ranking or the entire new one.

The current pointer is only replaced *after* a candidate view has been built
successfully; a build failure leaves the previous complete view in place.
"""

import hashlib
import threading

from app.domain.ranking import build_view
from app.errors import Conflict
from app.jsoncodec import dump, load


class RankingRegistry:
    def __init__(self, max_views=4):
        self._build_lock = threading.Lock()
        self._pointer_lock = threading.Lock()
        self._views = {}
        self._policy_cache = {}
        self._max_views = max(1, max_views)
        self._current_generation = None
        self._current = None

    # -- policy cache (policy revisions are immutable rows) ------------------

    def policy(self, db, revision, loader):
        cached = self._policy_cache.get(revision)
        if cached is not None:
            return cached
        policy = loader(db, revision)
        self._policy_cache[revision] = policy
        return policy

    # -- view cache ----------------------------------------------------------

    def view_for(self, db, release):
        generation = release["generation"]
        view = self._views.get(generation)
        if view is not None:
            return view
        with self._build_lock:
            view = self._views.get(generation)
            if view is None:
                view = self._load_verified_view(db, release)
                self._views[generation] = view
                self._evict_locked(generation)
            return view

    @staticmethod
    def _load_verified_view(db, release):
        """Stream release documents into a compact view while verifying checksum.

        The digest is computed over the same canonical framing as
        ``releases.checked_snapshot`` / ``inventory.snapshot_digest``.  Only one
        parsed document is alive at a time, which keeps peak memory flat at scale.
        """
        generation = release["generation"]
        hasher = hashlib.sha256()
        hasher.update(b"[")
        index = 0

        def documents():
            nonlocal index
            cursor = db.execute(
                "SELECT document_id, sequence, body FROM release_documents "
                "WHERE generation=? ORDER BY document_id", (generation,))
            for row in cursor:
                if index:
                    hasher.update(b",")
                body = load(row["body"])
                hasher.update(dump([row["document_id"], row["sequence"], body]).encode("utf-8"))
                index += 1
                yield body

        view = build_view(documents(), generation=generation)
        hasher.update(b"]")
        if hasher.hexdigest() != release["checksum"]:
            raise Conflict("Published snapshot does not match its checksum")
        return view

    def _evict_locked(self, newest):
        if len(self._views) <= self._max_views:
            return
        for generation in sorted(self._views):
            if generation == newest:
                continue
            self._views.pop(generation, None)
            if len(self._views) <= self._max_views:
                break

    # -- atomic current-version pointer -------------------------------------

    def select(self, db, release):
        """Return the complete view for ``release`` and publish it as current."""
        view = self.view_for(db, release)
        with self._pointer_lock:
            self._current_generation = release["generation"]
            self._current = view
        return view

    def activate(self, store):
        """Read the committed live generation and atomically switch to its view."""
        from app.releases import active
        with store.transaction() as db:
            release = active(db)
            if release is None:
                with self._pointer_lock:
                    self._current_generation = None
                    self._current = None
                return None
            view = self.view_for(db, release)
            generation = release["generation"]
        with self._pointer_lock:
            # Only now, with the full candidate ranking constructed, do we swap.
            self._current_generation = generation
            self._current = view
        return generation

    def current(self):
        with self._pointer_lock:
            return self._current_generation, self._current

    @property
    def current_generation(self):
        with self._pointer_lock:
            return self._current_generation

    def reset(self):
        """Drop all cached views (test helper)."""
        with self._build_lock, self._pointer_lock:
            self._views.clear()
            self._policy_cache.clear()
            self._current_generation = None
            self._current = None
