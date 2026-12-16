"""GET /energy: energy and door openings per freezer, standouts and the store's hourly total."""
from datetime import UTC, datetime

import pytest

from storecloud.app import _energy_out, _standout
from storecloud.storeapi import EnergyHour

HOUR = datetime(2026, 11, 20, 8, tzinfo=UTC)


def row(freezer_id, hour_offset, kwh, openings, temp=-18.0):
    return EnergyHour(freezer_id=freezer_id, hour=datetime(2026, 11, 20, 8 + hour_offset, tzinfo=UTC),
                      energy_kwh=kwh, door_openings=openings, avg_temperature_c=temp)


def test_energy_endpoint_on_the_fake_store(client, worker):
    worker.run_once()
    body = client.get("/energy").json()
    assert body["hours"] == 24
    assert len(body["freezers"]) == 10
    assert len(body["store_by_hour"]) == 24
    energies = [f["energy_kwh"] for f in body["freezers"]]
    assert energies == sorted(energies, reverse=True)
    assert sum(f["energy_share_pct"] for f in body["freezers"]) == pytest.approx(100.0, abs=0.2)
    hours = [h["hour"] for h in body["store_by_hour"]]
    assert hours == sorted(hours)
    assert abs(sum(h["energy_kwh"] for h in body["store_by_hour"]) - sum(energies)) < 0.5


def test_frys_09_is_the_door_standout(client, worker):
    worker.run_once()
    freezers = {f["freezer_id"]: f for f in client.get("/energy").json()["freezers"]}
    assert freezers["frys-09"]["standout_doors"] is True
    assert [f for f in freezers.values() if f["standout_doors"]] == [freezers["frys-09"]]
    assert freezers["frys-09"]["name"] == "Frys 9"


def test_hours_are_checked(client):
    assert client.get("/energy", params={"hours": 0}).status_code == 422
    assert client.get("/energy", params={"hours": 169}).status_code == 422
    assert client.get("/energy", params={"hours": 168}).json()["hours"] == 168


def test_store_failure_is_502(client, store, worker):
    store.token = "changed"
    assert client.get("/energy").status_code == 502


def test_standout_needs_1_5_times_the_median_and_the_maximum():
    assert _standout({"a": 10, "b": 10, "c": 14}) is None       # 14 < 1.5 * 10
    assert _standout({"a": 10, "b": 10, "c": 15}) == "c"        # 15 >= 1.5 * 10
    assert _standout({"a": 1, "b": 1, "c": 1}) is None          # nothing stands out
    assert _standout({}) is None


def test_freezers_sorted_by_energy_and_hours_oldest_first():
    rows = [row("frys-02", 1, 2.0, 5), row("frys-01", 0, 1.0, 1), row("frys-02", 0, 2.0, 5),
            row("frys-01", 1, 1.0, 1)]
    body = _energy_out(2, rows, {"frys-01": "Frys 1"}).model_dump()
    assert [f["freezer_id"] for f in body["freezers"]] == ["frys-02", "frys-01"]
    assert body["freezers"][1]["name"] == "Frys 1"
    assert body["freezers"][0]["name"] == "frys-02"              # fallback to the id
    assert body["freezers"][0]["energy_kwh"] == 4.0
    assert body["freezers"][0]["energy_share_pct"] == 66.7
    assert [h["energy_kwh"] for h in body["store_by_hour"]] == [3.0, 3.0]
    assert body["store_by_hour"][0]["hour"] < body["store_by_hour"][1]["hour"]


def test_energy_and_door_standouts_are_separate_freezers():
    rows = [row("a", 0, 5.0, 1), row("b", 0, 1.0, 1), row("c", 0, 1.0, 9)]
    freezers = {f["freezer_id"]: f for f in _energy_out(1, rows, {}).model_dump()["freezers"]}
    assert (freezers["a"]["standout_energy"], freezers["a"]["standout_doors"]) == (True, False)
    assert (freezers["c"]["standout_energy"], freezers["c"]["standout_doors"]) == (False, True)
    assert not any(f["standout_energy"] for f in freezers.values() if f["freezer_id"] != "a")


def test_no_rows_gives_an_empty_answer():
    body = _energy_out(24, [], {}).model_dump()
    assert body == {"hours": 24, "freezers": [], "store_by_hour": []}

