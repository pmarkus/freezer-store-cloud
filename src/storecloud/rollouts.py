"""Software rollouts: one version brought to a set of freezers, carried out in the background.

A rollout lives in memory (docs/features/remote-software-installation.md#rollout-state). Each
pass of the worker sends the install command to the freezers still `pending` and follows the
installs the store API reports for them (docs/store-api.md).
"""
import copy
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from storecloud.storeapi import FreezerState, Install, StoreApi, StoreApiError

log = logging.getLogger(__name__)

# Install commands that failed for a reason other than a busy freezer. A busy freezer
# (`install_in_progress`) is waited for, not counted: it can take as long as a real install.
MAX_FAILED_ATTEMPTS = 5

PENDING = "pending"
FINISHED = ("installed", "failed")   # freezer states that will not change again
RUNNING, COMPLETED, FAILED_ROLLOUT = "running", "completed", "failed"


class RolloutRefused(Exception):
    """The rollout cannot be started. `status` is the HTTP status the service answers with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


@dataclass
class FreezerProgress:
    freezer_id: str
    state: str = PENDING          # pending, downloading, installing, installed, failed
    attempts: int = 0             # install commands that failed for other reasons than a busy freezer
    error: str | None = None
    install_id: str | None = None  # the install the store API gave for our command


@dataclass
class Rollout:
    id: int
    version: str
    created_at: float
    state: str = RUNNING          # running, completed (all installed), failed (some gave up)
    finished_at: float | None = None
    freezers: list[FreezerProgress] = field(default_factory=list)


class Rollouts:
    """Keeps the rollouts of this service and carries them out. Thread-safe: the API starts
    and reads rollouts while the worker thread advances them."""

    def __init__(self, api: StoreApi, clock: Callable[[], float]):
        self.api, self.clock = api, clock
        self.lock = threading.Lock()
        self._rollouts: list[Rollout] = []   # oldest first
        self._next_id = 1

    def start(self, version: str, freezer_ids: list[str] | None, store_freezers: list[FreezerState]) -> Rollout:
        """Starts a rollout. Without `freezer_ids` it covers the freezers not on `version` yet."""
        known = {f.id: f for f in store_freezers}
        if freezer_ids is None:
            ids = [f.id for f in store_freezers if f.software_version != version]
        else:
            unknown = [freezer_id for freezer_id in freezer_ids if freezer_id not in known]
            if unknown:
                raise RolloutRefused(422, f"unknown freezers: {', '.join(unknown)}")
            ids = list(dict.fromkeys(freezer_ids))   # the order given, without repeats
        with self.lock:
            if any(r.state == RUNNING for r in self._rollouts):
                raise RolloutRefused(409, "another rollout is running")
            rollout = Rollout(id=self._next_id, version=version, created_at=self.clock(),
                              freezers=[FreezerProgress(freezer_id) for freezer_id in ids])
            self._next_id += 1
            self._rollouts.append(rollout)
            self._settle(rollout)
            return copy.deepcopy(rollout)

    def all(self) -> list[Rollout]:
        """Newest first."""
        with self.lock:
            return copy.deepcopy(list(reversed(self._rollouts)))

    def get(self, rollout_id: int) -> Rollout | None:
        with self.lock:
            rollout = next((r for r in self._rollouts if r.id == rollout_id), None)
            return copy.deepcopy(rollout) if rollout else None

    def run_once(self) -> None:
        """One pass over the running rollouts. Failures of single freezers are recorded on the
        freezer and retried on the next pass; only a failed read of the store stops the pass."""
        with self.lock:
            if not any(r.state == RUNNING for r in self._rollouts):
                return
        freezers = {f.id: f for f in self.api.freezers()}   # store calls happen outside the lock
        with self.lock:
            for rollout in self._rollouts:
                if rollout.state != RUNNING:
                    continue
                for progress in rollout.freezers:
                    if progress.state not in FINISHED:
                        self._step(rollout, progress, freezers.get(progress.freezer_id))
                self._settle(rollout)

    def _step(self, rollout: Rollout, progress: FreezerProgress, freezer: FreezerState | None) -> None:
        if freezer is None:
            self._fail(progress, "the freezer is no longer in the store")
        elif progress.state == PENDING:
            self._send(rollout, progress)
        elif progress.install_id and freezer.install and freezer.install.id == progress.install_id:
            self._follow(progress, freezer.install)

    def _send(self, rollout: Rollout, progress: FreezerProgress) -> None:
        try:
            install = self.api.install(progress.freezer_id, rollout.version)
        except StoreApiError as error:
            if error.code == "already_installed":
                progress.state, progress.error = "installed", None
            elif error.code == "install_in_progress":
                progress.error = error.message        # wait for the install in progress, then retry
            elif error.status < 500 and error.status != 409:
                self._fail(progress, str(error))      # refused for good (unknown version or freezer)
            else:
                self._failed_attempt(progress, str(error))
        except httpx.HTTPError as error:
            self._failed_attempt(progress, str(error))
        else:
            progress.install_id = install.id
            self._follow(progress, install)


    @staticmethod
    def _follow(progress: FreezerProgress, install: Install) -> None:
        progress.state = install.state
        progress.error = (install.error or "the install failed") if install.state == "failed" else None

    def _failed_attempt(self, progress: FreezerProgress, message: str) -> None:
        progress.attempts += 1
        progress.error = message
        if progress.attempts >= MAX_FAILED_ATTEMPTS:
            self._fail(progress, f"gave up after {progress.attempts} attempts: {message}")

    @staticmethod
    def _fail(progress: FreezerProgress, message: str) -> None:
        progress.state, progress.error = "failed", message

    def _settle(self, rollout: Rollout) -> None:
        if rollout.state != RUNNING or any(p.state not in FINISHED for p in rollout.freezers):
            return
        rollout.state = (COMPLETED if all(p.state == "installed" for p in rollout.freezers)
                         else FAILED_ROLLOUT)
        rollout.finished_at = self.clock()
