"""Rollouts: the service carries one version to freezers in the background (unit tests on the fake store)."""
import pytest

from storecloud.rollouts import MAX_FAILED_ATTEMPTS, RolloutRefused, Rollouts
from storecloud.storeapi import StoreApiError


class Broken:
    """A store API whose install call fails `times` times per freezer with `error`, then passes through."""

    def __init__(self, api, error, times):
        self.api, self.error, self.times = api, error, times
        self.failed = {}

    def __getattr__(self, name):
        return getattr(self.api, name)

    def install(self, freezer_id, version):
        if self.failed.get(freezer_id, 0) < self.times:
            self.failed[freezer_id] = self.failed.get(freezer_id, 0) + 1
            raise self.error
        return self.api.install(freezer_id, version)


@pytest.fixture
def rollouts(api, clock):
    return Rollouts(api, clock)


def run_until_done(rollouts, clock, rollout_id, limit=200):
    for _ in range(limit):
        rollouts.run_once()
        rollout = rollouts.get(rollout_id)
        if rollout.state != "running":
            return rollout
        clock.advance(1)
    raise AssertionError("rollout did not finish")


def freezers(api):
    return api.freezers()


def test_default_covers_freezers_not_on_the_version(rollouts, api, clock):
    rollout = rollouts.start("2.0.0", None, freezers(api))
    assert [p.freezer_id for p in rollout.freezers] == [f"frys-{n:02d}" for n in range(1, 11)]
    assert {p.state for p in rollout.freezers} == {"pending"}


def test_chosen_freezers_keep_their_order_without_repeats(rollouts, api):
    rollout = rollouts.start("2.0.0", ["frys-03", "frys-01", "frys-03"], freezers(api))
    assert [p.freezer_id for p in rollout.freezers] == ["frys-03", "frys-01"]


def test_unknown_freezer_is_refused(rollouts, api):
    with pytest.raises(RolloutRefused) as refused:
        rollouts.start("2.0.0", ["frys-01", "frys-99"], freezers(api))
    assert refused.value.status == 422


def test_only_one_running_rollout(rollouts, api, clock):
    first = rollouts.start("2.0.0", ["frys-01"], freezers(api))
    with pytest.raises(RolloutRefused) as refused:
        rollouts.start("2.0.0", ["frys-02"], freezers(api))
    assert refused.value.status == 409
    run_until_done(rollouts, clock, first.id)
    assert rollouts.start("2.0.0", ["frys-02"], freezers(api)).id == first.id + 1


def test_rollout_installs_each_freezer_and_completes(rollouts, api, store, clock):
    rollout = rollouts.start("2.0.0", ["frys-01", "frys-02"], freezers(api))
    done = run_until_done(rollouts, clock, rollout.id)
    assert done.state == "completed"
    assert done.finished_at is not None
    assert [p.state for p in done.freezers] == ["installed", "installed"]
    assert store.freezers["frys-01"].software_version == "2.0.0"
    assert len(store.installs) == 2


def test_progress_follows_the_store_states(rollouts, api, clock):
    rollout = rollouts.start("2.0.0", ["frys-01"], freezers(api))
    rollouts.run_once()
    assert rollouts.get(rollout.id).freezers[0].state == "downloading"
    clock.advance(13)
    rollouts.run_once()
    assert rollouts.get(rollout.id).freezers[0].state == "installing"


def test_busy_freezer_is_waited_for_not_counted(rollouts, api, store, clock):
    store.start_install("frys-01", "2.0.0")   # someone else's install
    rollout = rollouts.start("2.0.0", ["frys-01"], freezers(api))
    for _ in range(MAX_FAILED_ATTEMPTS + 2):
        rollouts.run_once()
        clock.advance(1)
    progress = rollouts.get(rollout.id).freezers[0]
    assert progress.state == "pending" and progress.attempts == 0
    assert progress.error and "already installing" in progress.error
    done = run_until_done(rollouts, clock, rollout.id)
    assert done.state == "completed"


def test_freezer_already_on_version_counts_as_installed(rollouts, api, store, clock):
    rollout = rollouts.start("2.0.0", ["frys-01"], freezers(api))
    store.freezers["frys-01"].software_version = "2.0.0"   # changed by someone else meanwhile
    done = run_until_done(rollouts, clock, rollout.id)
    assert done.freezers[0].state == "installed"
    assert done.state == "completed"


def test_transient_store_errors_are_retried(api, clock, store):
    flaky = Broken(api, StoreApiError(503, "error", "busy"), times=2)  # two failures per freezer
    rollouts = Rollouts(flaky, clock)
    rollout = rollouts.start("2.0.0", ["frys-01"], flaky.freezers())
    done = run_until_done(rollouts, clock, rollout.id)
    assert done.state == "completed"


def test_freezer_gives_up_after_repeated_failures(api, clock, store):
    flaky = Broken(api, StoreApiError(500, "error", "boom"), times=MAX_FAILED_ATTEMPTS)
    flaky.times = MAX_FAILED_ATTEMPTS
    rollouts = Rollouts(flaky, clock)
    rollout = rollouts.start("2.0.0", ["frys-01"], flaky.freezers())
    done = run_until_done(rollouts, clock, rollout.id)
    assert done.state == "failed"
    assert done.freezers[0].state == "failed" and "gave up" in done.freezers[0].error


def test_refused_for_good_fails_the_freezer_at_once(api, clock, store):
    flaky = Broken(api, StoreApiError(404, "unknown_version", "no"), times=1)
    rollouts = Rollouts(flaky, clock)
    rollout = rollouts.start("2.0.0", ["frys-01"], flaky.freezers())
    rollouts.run_once()
    assert rollouts.get(rollout.id).freezers[0].state == "failed"


def test_store_read_failure_keeps_rollout_running(rollouts, api, store, clock):
    rollout = rollouts.start("2.0.0", ["frys-01"], freezers(api))

    def broken_read():
        raise StoreApiError(502, "error", "down")

    rollouts.api = type("Down", (), {"freezers": staticmethod(broken_read)})()
    with pytest.raises(StoreApiError):
        rollouts.run_once()
    assert rollouts.get(rollout.id).state == "running"


def test_newest_first_and_unknown_id(rollouts, api, clock):
    first = rollouts.start("2.0.0", ["frys-01"], freezers(api))
    run_until_done(rollouts, clock, first.id)
    second = rollouts.start("2.0.0", ["frys-02"], freezers(api))
    assert [r.id for r in rollouts.all()] == [second.id, first.id]
    assert rollouts.get(999) is None


def test_returned_rollouts_are_copies(rollouts, api):
    rollout = rollouts.start("2.0.0", ["frys-01"], freezers(api))
    rollout.freezers[0].state = "installed"
    assert rollouts.get(rollout.id).freezers[0].state == "pending"
