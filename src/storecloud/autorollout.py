"""Automatic rollouts: the worker starts a rollout by itself when the store offers software newer
than any freezer runs (docs/rollouts.md#automatic-rollouts). It uses `Rollouts` like the API does.

Each version is attempted at most once: it is recorded in the database (`AutoRolloutAttempt`)
before the rollout starts, so a restart neither retries a failed version nor re-rolls a
finished one.
"""
import logging
from collections.abc import Callable

import httpx
from packaging.version import InvalidVersion, Version

from storecloud.db import AutoRolloutAttempt, Database
from storecloud.rollouts import RUNNING, RolloutRefused, Rollouts
from storecloud.storeapi import StoreApi, StoreApiError

log = logging.getLogger(__name__)


def parse(version: str) -> Version | None:
    """A release version (PEP 440). Unparsable versions and pre-releases give None."""
    try:
        parsed = Version(version)
    except InvalidVersion:
        return None
    return None if parsed.is_prerelease else parsed


class AutoRollout:
    def __init__(self, api: StoreApi, db: Database, rollouts: Rollouts, clock: Callable[[], float],
                 enabled: bool):
        self.api, self.db, self.rollouts, self.clock, self.enabled = api, db, rollouts, clock, enabled
        self._started: tuple[str, int] | None = None   # (version, rollout id) started by this process

    def run_once(self) -> None:
        """Called once per worker pass, after the freezers were read. Does nothing when disabled."""
        if not self.enabled:
            return
        self._settle_started()
        if any(r.state == RUNNING for r in self.rollouts.all()):
            log.info("auto rollout: skipped, another rollout is running")
            return
        installed = self._highest_installed()
        if installed is None:
            log.info("auto rollout: skipped, no freezer software version known yet")
            return
        candidate = self._next_version(installed)
        if candidate is None:
            return
        self.db.save_auto_rollout_attempt(AutoRolloutAttempt(
            version=str(candidate), started_at=self.clock(), outcome=RUNNING))
        try:
            rollout = self.rollouts.start(str(candidate), None, self.api.freezers())
        except RolloutRefused as refused:
            self.db.delete_auto_rollout_attempt(str(candidate))
            log.info("auto rollout: %s not started, %s", candidate, refused.message)
            return
        except (StoreApiError, httpx.HTTPError) as error:   # the store cannot be read: try on a later pass
            self.db.delete_auto_rollout_attempt(str(candidate))
            log.warning("auto rollout: %s not started, the store failed: %s", candidate, error)
            return
        self._started = (str(candidate), rollout.id)
        self.db.update_auto_rollout_outcome(str(candidate), RUNNING)
        log.info("auto rollout: started %s as rollout %d (highest installed: %s)",
                 candidate, rollout.id, installed or "none")

    def _highest_installed(self) -> Version | None:
        """The highest release version any freezer runs; None when no freezer is known or readable."""
        versions = [parse(f.software_version) for f in self.db.freezers()]
        return max((v for v in versions if v is not None), default=None)

    def _next_version(self, installed: Version | None) -> Version | None:
        """The highest offered version that is newer than `installed` and was not attempted yet."""
        attempted = {a.version for a in self.db.auto_rollout_attempts()}
        try:
            offered = self.api.software()
        except (StoreApiError, httpx.HTTPError) as error:
            log.warning("auto rollout: software list not read: %s", error)
            return None
        newer = []
        for software in offered:
            version = parse(software.version)
            if version is None:
                log.info("auto rollout: ignoring version %r, not a release version", software.version)
            elif version <= installed:
                continue
            elif str(version) in attempted or software.version in attempted:
                log.info("auto rollout: not retrying %s, it was attempted before", software.version)
            else:
                newer.append(version)
        return max(newer, default=None)

    def _settle_started(self) -> None:
        """Records how the rollout started by this process ended. An attempt still `running` after a
        restart has no rollout any more: it is marked interrupted and not retried."""
        for attempt in self.db.auto_rollout_attempts():
            if attempt.outcome != RUNNING:
                continue
            if self._started and self._started[0] == attempt.version:
                rollout = self.rollouts.get(self._started[1])
                if rollout is None or rollout.state == RUNNING:
                    continue
                outcome = rollout.state
                self._started = None
            else:
                outcome = "interrupted"
            self.db.update_auto_rollout_outcome(attempt.version, outcome)
            log.warning("auto rollout: %s ended as %s", attempt.version, outcome)
