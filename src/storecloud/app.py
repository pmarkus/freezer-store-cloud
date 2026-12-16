"""HTTP API, dashboard and background work of the store's cloud service."""
import logging
import statistics
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from storecloud.autorollout import AutoRollout
from storecloud.config import Settings
from storecloud.db import Database, Freezer
from storecloud.maintenance import Approver
from storecloud.rollouts import Rollout, RolloutRefused, Rollouts
from storecloud.storeapi import EnergyHour, Software, StoreApi, StoreApiError, http_client
from storecloud.sync import sync_freezers

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
Status = Literal["online", "offline"]


class FreezerOut(BaseModel):
    id: str
    name: str
    status: Status
    last_seen: datetime
    software_version: str
    temperature_c: float
    setpoint_c: float
    door_open: bool
    defrosting: bool
    alarm: bool


class ReadingOut(BaseModel):
    ts: datetime
    temperature_c: float
    setpoint_c: float
    door_open: bool
    defrosting: bool


class Summary(BaseModel):
    version: str                      # the version of the running service (its git SHA when built by make deploy)
    store: str | None                 # name of the store, once the store API has answered
    freezers: int
    online: int
    offline: int
    alarms: int
    software: dict[str, int]          # software version -> number of freezers
    last_sync: datetime | None
    sync_error: str | None            # why the last read of the store API failed, if it did


class FreezerProgressOut(BaseModel):
    freezer_id: str
    state: str


class RolloutOut(BaseModel):
    id: int
    version: str
    state: Literal["running", "completed", "failed"]
    created_at: datetime
    finished_at: datetime | None
    freezers: list[FreezerProgressOut]


class RolloutIn(BaseModel):
    version: str
    freezer_ids: list[str] | None = None   # default: every freezer not on the version yet


class DecisionOut(BaseModel):
    request_id: str
    freezer_id: str
    action: str
    params: dict[str, Any]
    technician: str | None
    decision: Literal["approve", "reject"]
    reason: str | None
    decided_at: datetime


def _utc(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


def _rollout_out(rollout: Rollout) -> RolloutOut:
    return RolloutOut(
        id=rollout.id, version=rollout.version, state=rollout.state, created_at=_utc(rollout.created_at),
        finished_at=_utc(rollout.finished_at) if rollout.finished_at is not None else None,
        freezers=[FreezerProgressOut(freezer_id=p.freezer_id, state=p.state) for p in rollout.freezers],
    )


class FreezerEnergyOut(BaseModel):
    freezer_id: str
    name: str
    energy_kwh: float
    door_openings: int
    avg_temperature_c: float
    energy_share_pct: float
    standout_energy: bool
    standout_doors: bool


class HourEnergyOut(BaseModel):
    hour: datetime
    energy_kwh: float


class EnergyOut(BaseModel):
    hours: int
    freezers: list[FreezerEnergyOut]      # by energy_kwh, highest first
    store_by_hour: list[HourEnergyOut]    # oldest first


def _standout(values: dict[str, float]) -> str | None:
    """The one freezer whose value is the maximum and at least 1.5 times the median of all freezers."""
    if not values:
        return None
    top = max(values, key=values.get)
    if values[top] > 0 and values[top] >= 1.5 * statistics.median(values.values()):
        return top
    return None


def _energy_out(hours: int, rows: list[EnergyHour], names: dict[str, str]) -> EnergyOut:
    per_freezer: dict[str, list[EnergyHour]] = {}
    per_hour: dict[datetime, float] = {}
    for row in rows:
        per_freezer.setdefault(row.freezer_id, []).append(row)
        per_hour[row.hour] = per_hour.get(row.hour, 0.0) + row.energy_kwh

    totals = {fid: sum(r.energy_kwh for r in rs) for fid, rs in per_freezer.items()}
    openings = {fid: sum(r.door_openings for r in rs) for fid, rs in per_freezer.items()}
    grand_total = sum(totals.values())
    energy_standout = _standout(totals)
    doors_standout = _standout({fid: float(n) for fid, n in openings.items()})

    freezers = [
        FreezerEnergyOut(
            freezer_id=fid, name=names.get(fid, fid), energy_kwh=round(totals[fid], 2),
            door_openings=openings[fid],
            avg_temperature_c=round(statistics.fmean(r.avg_temperature_c for r in per_freezer[fid]), 1),
            energy_share_pct=round(100 * totals[fid] / grand_total, 1) if grand_total else 0.0,
            standout_energy=fid == energy_standout, standout_doors=fid == doors_standout,
        )
        for fid in sorted(totals, key=lambda f: (-totals[f], f))
    ]
    return EnergyOut(
        hours=hours, freezers=freezers,
        store_by_hour=[HourEnergyOut(hour=hour, energy_kwh=round(kwh, 2))
                       for hour, kwh in sorted(per_hour.items())],
    )


class Worker:
    """Background work, one pass every poll interval: read the freezers, carry out rollouts,
    decide maintenance requests."""

    def __init__(self, api: StoreApi, db: Database, clock: Callable[[], float], interval: float,
                 auto_rollout: bool = False):
        self.api, self.db, self.clock, self.interval = api, db, clock, interval
        self.approver = Approver(api, db, clock)
        self.rollouts = Rollouts(api, clock)
        self.auto_rollout = AutoRollout(api, db, self.rollouts, clock, enabled=auto_rollout)
        self.store_name: str | None = None
        self.last_sync: float | None = None
        self.error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> None:
        try:
            if self.store_name is None:
                self.store_name = self.api.store().name
            sync_freezers(self.api, self.db)
            self.rollouts.run_once()
            self.auto_rollout.run_once()   # after the rollouts, so a finished one is recorded in this pass
            self.approver.run_once()
            self.last_sync, self.error = self.clock(), None
        except Exception as error:  # noqa: BLE001 - the loop must survive any failed pass
            self.error = str(error)
            log.warning("pass failed: %s", error)

    def start(self) -> None:
        def loop() -> None:
            while not self._stop.is_set():
                self.run_once()
                self._stop.wait(self.interval)

        self._thread = threading.Thread(target=loop, name="worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)


def create_app(settings: Settings | None = None, store_api: StoreApi | None = None,
               clock: Callable[[], float] = time.time, background: bool = True) -> FastAPI:
    """`store_api` replaces the client built from the settings (tests). With `background=False`
    nothing runs by itself; call `app.state.worker.run_once()`."""
    settings = settings or Settings()
    api = store_api or StoreApi(http_client(settings.store_api_url, settings.store_api_token))
    db = Database(settings.database_url)
    worker = Worker(api, db, clock, settings.poll_interval_seconds, auto_rollout=settings.auto_rollout)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if background:
            worker.start()
        yield
        worker.stop()

    app = FastAPI(title="Store cloud", version="0.1.0", lifespan=lifespan)
    app.state.db = db
    app.state.worker = worker
    rollouts = worker.rollouts

    def freezer_out(freezer: Freezer) -> FreezerOut:
        seen_recently = clock() - freezer.last_seen <= settings.offline_after_seconds
        return FreezerOut(
            id=freezer.id, name=freezer.name, status="online" if freezer.online and seen_recently else "offline",
            last_seen=_utc(freezer.last_seen), software_version=freezer.software_version,
            temperature_c=freezer.temperature_c, setpoint_c=freezer.setpoint_c, door_open=freezer.door_open,
            defrosting=freezer.defrosting,
            alarm=freezer.temperature_c > (
                settings.defrost_alarm_above_c if freezer.defrosting else settings.alarm_above_c),
        )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/freezers")
    def list_freezers(status: Status | None = None) -> list[FreezerOut]:
        freezers = [freezer_out(f) for f in db.freezers()]
        return [f for f in freezers if status is None or f.status == status]

    @app.get("/freezers/{freezer_id}")
    def get_freezer(freezer_id: str) -> FreezerOut:
        freezer = db.freezer(freezer_id)
        if freezer is None:
            raise HTTPException(404, "unknown freezer")
        return freezer_out(freezer)

    @app.get("/freezers/{freezer_id}/readings")
    def get_readings(freezer_id: str, limit: int = Query(50, ge=1, le=1000)) -> list[ReadingOut]:
        """Newest first."""
        if db.freezer(freezer_id) is None:
            raise HTTPException(404, "unknown freezer")
        return [ReadingOut(ts=_utc(r.ts), temperature_c=r.temperature_c, setpoint_c=r.setpoint_c,
                           door_open=r.door_open, defrosting=r.defrosting)
                for r in db.readings(freezer_id, limit)]

    @app.get("/summary")
    def summary() -> Summary:
        freezers = [freezer_out(f) for f in db.freezers()]
        online = sum(f.status == "online" for f in freezers)
        software: dict[str, int] = {}
        for freezer in freezers:
            software[freezer.software_version] = software.get(freezer.software_version, 0) + 1
        return Summary(
            version=settings.app_version, store=worker.store_name, freezers=len(freezers),
            online=online, offline=len(freezers) - online,
            alarms=sum(f.alarm for f in freezers), software=software,
            last_sync=_utc(worker.last_sync) if worker.last_sync else None, sync_error=worker.error,
        )

    @app.get("/software")
    def software() -> list[Software]:
        """The software that can be installed, as listed by the store API."""
        try:
            return api.software()
        except StoreApiError as error:
            raise HTTPException(502, str(error)) from error

    @app.post("/rollouts", status_code=201)
    def start_rollout(body: RolloutIn) -> RolloutOut:
        """Brings the chosen freezers (default: those not on the version yet) to one software version."""
        try:
            installable = {s.version for s in api.software()}
            if body.version not in installable:
                raise HTTPException(404, f"software {body.version} is not installable")
            rollout = rollouts.start(body.version, body.freezer_ids, api.freezers())
        except RolloutRefused as refused:
            raise HTTPException(refused.status, refused.message) from refused
        except (StoreApiError, httpx.HTTPError) as error:
            raise HTTPException(502, str(error)) from error
        return _rollout_out(rollout)

    @app.get("/rollouts")
    def list_rollouts() -> list[RolloutOut]:
        """Newest first."""
        return [_rollout_out(r) for r in rollouts.all()]

    @app.get("/rollouts/{rollout_id}")
    def get_rollout(rollout_id: int) -> RolloutOut:
        rollout = rollouts.get(rollout_id)
        if rollout is None:
            raise HTTPException(404, "unknown rollout")
        return _rollout_out(rollout)

    @app.get("/energy")
    def energy(hours: int = Query(24, ge=1, le=168)) -> EnergyOut:
        """Energy use and door openings of the last `hours` hours, from the store API."""
        try:
            rows = api.energy(hours)
        except (StoreApiError, httpx.HTTPError) as error:
            raise HTTPException(502, str(error)) from error
        names = {f.id: f.name for f in db.freezers()}
        return _energy_out(hours, rows, names)

    @app.get("/maintenance-requests")
    def maintenance_requests(limit: int = Query(50, ge=1, le=500)) -> list[DecisionOut]:
        """The maintenance requests this service decided, newest first."""
        return [DecisionOut(request_id=d.request_id, freezer_id=d.freezer_id, action=d.action, params=d.params,
                            technician=d.technician, decision=d.decision, reason=d.reason,
                            decided_at=_utc(d.decided_at))
                for d in db.decisions(limit)]

    @app.get("/", include_in_schema=False)
    def dashboard() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    return app
