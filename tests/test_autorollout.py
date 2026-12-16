"""Automatic rollouts: the worker starts a rollout for newer software by itself (fake store, controlled clock)."""
import pytest

from storecloud.app import create_app
from storecloud.config import Settings
from storecloud.fakestore import app as fake_app_module
from storecloud.fakestore import world
from storecloud.fakestore.app import in_process_api
from storecloud.fakestore.world import FakeStore, Timings
from storecloud.rollouts import RUNNING
from storecloud.storeapi import Software, StoreApiError


@pytest.fixture
def offer(monkeypatch):
    """Replace the store's software list (listing and installing) with these versions, 1.4.2 included."""
    def offer_versions(*versions):
        names = ["1.4.2", *versions]
        offered = [Software(version=v, released="2026-12-01", notes="test") for v in names]
        monkeypatch.setattr(world, "SOFTWARE", offered)
        monkeypatch.setattr(fake_app_module, "SOFTWARE", offered)
    return offer_versions


class Refusing:
    """A store API whose install calls are refused for good (the freezers never take the version)."""

    def __init__(self, api):
        self.api = api

    def __getattr__(self, name):
        return getattr(self.api, name)

    def install(self, freezer_id, version):
        raise StoreApiError(500, "error", "no install for you")


def make_app(store_api, clock, db_url, enabled=True):
    settings = Settings(_env_file=None, database_url=db_url, auto_rollout=enabled)
    return create_app(settings, store_api=store_api, clock=clock, background=False)


def run_passes(app, clock, passes=200):
    worker = app.state.worker
    for _ in range(passes):
        worker.run_once()
        clock.advance(1)
        if not any(r.state == RUNNING for r in worker.rollouts.all()):
            return
    raise AssertionError("rollout did not finish")


@pytest.fixture
def fast_store(clock):
    return FakeStore(clock=clock, timings=Timings(download=1, install=1))


@pytest.fixture
def api_for(fast_store):
    return in_process_api(fast_store)


def versions_of(app):
    return [r.version for r in app.state.worker.rollouts.all()]


def test_newer_version_triggers_one_rollout(offer, api_for, fast_store, clock, tmp_path):
    offer("2.0.0")
    app = make_app(api_for, clock, "sqlite://")
    app.state.worker.run_once()
    assert versions_of(app) == ["2.0.0"]
    assert len(app.state.worker.rollouts.all()[0].freezers) == 10
    run_passes(app, clock)
    assert app.state.worker.rollouts.all()[0].state == "completed"
    assert all(f.software_version == "2.0.0" for f in fast_store.freezers.values())
    app.state.worker.run_once()
    assert versions_of(app) == ["2.0.0"]   # nothing newer: no second rollout


def test_highest_newer_version_is_chosen(offer, api_for, clock):
    offer("2.0.0", "2.1.0", "2.0.5")
    app = make_app(api_for, clock, "sqlite://")
    app.state.worker.run_once()
    assert versions_of(app) == ["2.1.0"]


@pytest.mark.parametrize("offered", [
    ["1.4.2"],                  # the same version
    ["1.0.0"],                  # older: never a downgrade
    ["not-a-version"],          # unparsable
    ["2.0.0rc1"],               # pre-release
])
def test_same_older_or_unparsable_does_not_trigger(offer, api_for, clock, offered):
    offer(*offered)
    app = make_app(api_for, clock, "sqlite://")
    app.state.worker.run_once()
    assert versions_of(app) == []


def test_disabled_does_nothing(offer, api_for, clock):
    offer("2.0.0")
    app = make_app(api_for, clock, "sqlite://", enabled=False)
    app.state.worker.run_once()
    assert versions_of(app) == []


def test_running_rollout_blocks_the_automatic_one(offer, api_for, clock):
    offer("2.0.0")
    app = make_app(api_for, clock, "sqlite://")
    worker = app.state.worker
    manual = worker.rollouts.start("2.0.0", ["frys-01"], api_for.freezers())
    worker.run_once()
    assert [r.id for r in worker.rollouts.all()] == [manual.id]


def test_failed_version_is_not_retried(offer, fast_store, clock):
    offer("2.0.0")
    app = make_app(Refusing(in_process_api(fast_store)), clock, "sqlite://")
    worker = app.state.worker
    worker.run_once()
    run_passes(app, clock)
    assert worker.rollouts.all()[0].state == "failed"
    for _ in range(3):
        worker.run_once()
    assert len(worker.rollouts.all()) == 1


def test_failed_version_not_retried_after_restart(offer, fast_store, clock, tmp_path):
    offer("2.0.0")
    db_url = f"sqlite:///{tmp_path}/store.db"
    app = make_app(Refusing(in_process_api(fast_store)), clock, db_url)
    app.state.worker.run_once()
    run_passes(app, clock)
    restarted = make_app(in_process_api(fast_store), clock, db_url)
    for _ in range(3):
        restarted.state.worker.run_once()
    assert versions_of(restarted) == []


def test_restart_does_not_re_roll_a_completed_version(offer, fast_store, clock, tmp_path):
    offer("2.0.0")
    db_url = f"sqlite:///{tmp_path}/store.db"
    api = in_process_api(fast_store)
    app = make_app(api, clock, db_url)
    app.state.worker.run_once()
    run_passes(app, clock)
    fast_store.freezers["frys-04"].software_version = "1.4.2"   # someone puts the old software back
    restarted = make_app(api, clock, db_url)
    restarted.state.worker.run_once()
    assert versions_of(restarted) == []
    attempts = restarted.state.db.auto_rollout_attempts()
    assert [(a.version, a.outcome) for a in attempts] == [("2.0.0", "completed")]


def test_restart_during_a_rollout_marks_it_interrupted_and_does_not_retry(offer, fast_store, clock, tmp_path):
    offer("2.0.0")
    db_url = f"sqlite:///{tmp_path}/store.db"
    api = in_process_api(fast_store)
    app = make_app(api, clock, db_url)
    app.state.worker.run_once()          # started, still running
    restarted = make_app(api, clock, db_url)
    restarted.state.worker.run_once()
    assert versions_of(restarted) == []
    assert [(a.version, a.outcome) for a in restarted.state.db.auto_rollout_attempts()] == [
        ("2.0.0", "interrupted")]
