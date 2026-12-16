# Architecture

## Parts

| Part | Role |
|---|---|
| Freezers | Ten freezers in the store. They measure temperature, install software and carry out maintenance. |
| Store API | The only way to reach the freezers (`docs/store-api.md`). Hosted elsewhere; not ours to change. |
| Store cloud (`storecloud`) | This service. Reads the freezers through the store API, keeps their history, decides maintenance requests, serves an HTTP API and a dashboard. |
| SQLite | Freezers, readings and maintenance decisions. |
| Fake store (`storecloud.fakestore`) | A stand-in for freezers and store API, for development and tests. |

The service only makes outgoing calls to the store API. Nothing calls the service
except its own users, so it can run on a laptop.

## Modules

| Module | Content |
|---|---|
| `config.py` | Settings from the environment. |
| `storeapi.py` | Data shapes of the store API and `StoreApi`, one method per call. |
| `db.py` | Tables and `Database`, the only code that touches SQLAlchemy sessions. |
| `sync.py` | Copies freezer states and new readings from the store API to the database. |
| `maintenance.py` | Decides pending maintenance requests: checks the technician pass (signature, issuer, audience, times, technician) and the request (action, parameters, ranges). Fails closed. |
| `rollouts.py` | `Rollouts`: in-memory software rollouts, carried out one pass at a time by the worker. |
| `autorollout.py` | `AutoRollout`: with `AUTO_ROLLOUT` on, starts a rollout for the newest offered release newer than any freezer runs, once per version. Uses `Rollouts`. |
| `app.py` | `create_app`, the HTTP API, the dashboard and `Worker`, the background loop. |
| `energy.py` | Energy screen data: per-freezer sums, energy share, standout freezers (1.5x the median, the maximum) and the store total per hour. Used by `GET /energy`. |
| `static/index.html` | The dashboard: one page that reads the HTTP API. |
| `fakestore/world.py` | `FakeStore`: the ten freezers and their behaviour. |
| `fakestore/app.py` | The store API served from a `FakeStore`; `in_process_api` for tests. |

## Flow

Every `POLL_INTERVAL_SECONDS` the `Worker` does one pass:

1. `sync_freezers`: fetch all freezer states and new readings before opening a
   write transaction. Commit them together so readers see a complete snapshot.
   If a fetch fails, the previous snapshot stays intact.
2. `Rollouts.run_once`: for each running rollout, send the install command to the
   freezers still `pending` and copy the state of their installs from the store API.
   A rollout is `completed` when every freezer is `installed`, `failed` when a freezer
   gave up.
3. `AutoRollout.run_once` (only with `AUTO_ROLLOUT=true`): may start one rollout for a
   newer version, recorded in `auto_rollout_attempts` before it starts. It runs after step 2,
   so a rollout that finishes in this pass is recorded as finished.
4. `Approver.run_once`: fetch the pending maintenance requests, decide each one,
   send the decision to the store API and record it.

A failed pass is logged and shown as `sync_error` in `GET /summary`; the next pass
tries again.

Rollouts follow the store API's own rules (`docs/store-api.md`):

- A freezer that is busy installing (`409 install_in_progress`) is waited for and
  retried; it does not count as a failure.
- `409 already_installed` means the freezer is done and counts as `installed`.
- A `404` (unknown version or freezer) fails that freezer at once: retrying cannot help.
- Other errors (`5xx`, network) are retried on the next pass and count as attempts. After
  `MAX_FAILED_ATTEMPTS` (5) the freezer is `failed`; the other freezers carry on.
- A failed read of the freezers leaves the rollouts untouched until the next pass.
- Only one rollout runs at a time (`409` on `POST /rollouts` otherwise). Store calls
  are made outside the lock that guards the rollouts, so API reads do not wait for them.
- Rollouts are not persisted: after a restart the list is empty. An install already
  sent to a freezer keeps running there.
- Automatic rollouts (`autorollout.py`) follow the same rules and are persisted only as
  attempts per version, in the database: a restart does not retry or re-roll a version.

### Approval of maintenance requests

`maintenance.py` decides each pending request and fails closed: a request is approved
only when every check passes; anything else, including an unexpected error while
checking, is rejected with a reason. A failed read of the store's key leaves the request
pending for the next pass.

The checks, the known limits, the service desk procedure and the operator review are in
[`maintenance-approval.md`](maintenance-approval.md).

- **Pass.** Signed with the store's key from `GET /technician-pass-key`. The algorithm
  is that key's (`EdDSA`); the token header never chooses it, and `alg: none` and HMAC
  tokens are refused. `iss` must match the key and `aud` must contain this store (an `aud` list is accepted; see the known limits), and `exp`, `iat`, `sub`, `jti`
  must be present. `exp` may be at most 30 seconds past and `iat` at most 30 seconds
  ahead of the service's clock; a lifetime over one hour is refused. `sub` must be a
  non-empty string, and it is the technician recorded with the decision.
- **Key.** Cached for an hour. A pass whose signature fails triggers one refetch at most
  per minute, so a rotated key is picked up without accepting anything unverified.
- **Request.** `set_setpoint` takes exactly `setpoint_c`, a number from −30.0 to −12.0.
  `defrost` takes exactly `duration_minutes`, an integer from 5 to 60. Booleans, NaN,
  infinities, floats for `defrost`, and extra or missing parameters are refused. The
  freezer named by the request must be one the service knows.
- **Replay.** A pass may serve several requests: a technician legitimately makes several
  requests on one visit. Each request is decided once (see `run_once`), and the
  `jti` of a pass is not tracked.

A freezer is **offline** when the store API says so or when its `last_seen` is more
than `OFFLINE_AFTER_SECONDS` old. It has an **alarm** when it is warmer than
`ALARM_ABOVE_C`; while it defrosts the limit is `DEFROST_ALARM_ABOVE_C`, because a
defrost warms it a little. Both are computed when the API is asked.

## Deploy

`make deploy` (admin, host only; see the README) replaces the container and waits for
`GET /health` with `scripts/wait-healthy.sh`. The wait is bounded by `DEPLOY_TIMEOUT` (default
1800 s) and returns as soon as `/health` answers. A container that has exited, died or is
restarting (a crash loop under `unless-stopped`) fails the deploy at once. On timeout the previous image is restarted. The old container gets `STOP_TIMEOUT`
(default 30 s) to stop. The poller `scripts/watch-deploy.sh` runs one deploy at a time, and a
failed SHA is not retried until origin gets a new commit.

The service starts answering `/health` without waiting for the store: the `Worker` runs its first
pass in a background thread started by the lifespan, and `sync_freezers` does not gate the route.
The database tables are created in `create_app` before the server accepts connections.

## HTTP API of the service

| Call | Returns |
|---|---|
| `GET /health` | `{"status": "ok"}` |
| `GET /freezers?status=online\|offline` | Freezers with status, temperature, setpoint, door, defrost, software version, alarm |
| `GET /freezers/{id}` | One freezer |
| `GET /freezers/{id}/readings?limit=` | Readings, newest first |
| `GET /summary` | Counts, software versions in use, time and error of the last pass |
| `GET /software` | Installable software, as listed by the store API |
| `GET /energy?hours=` | Energy use, door openings and standouts per freezer (1 to 168 hours, default 24), and the store's total per hour; `502` when the store API fails |
| `POST /rollouts` `{"version", "freezer_ids"?}` | Starts a rollout (`201`). `404` version not installable, `422` unknown freezer, `409` another rollout is running. Default: freezers not on the version. |
| `GET /rollouts` | Rollouts, newest first |
| `GET /rollouts/{id}` | One rollout with the state of every freezer (`404` if unknown) |
| `GET /maintenance-requests?limit=` | Decided maintenance requests, newest first |
| `GET /energy?hours=` | Energy per freezer over the last `hours` (1 to 168, default 24), the store total per hour. Calls `StoreApi.energy`; a store error is `502`. See [`energy.md`](energy.md). |
| `GET /` | Dashboard |

## The fake store

`FakeStore` follows `docs/store-api.md`. Its state moves with a clock that is passed
in, so unit tests control time. Its freezers are well behaved: they are reachable and
an install command succeeds.

Installs follow the timings in `Timings` (download, then install). Hooks for tests:
`enqueue_request` (a technician asks for maintenance) and `mint_pass`.

## Design rules

- Only `storeapi.py` knows HTTP details of the store API; only `db.py` opens sessions.
- Logic takes its clock and its `StoreApi` as parameters, so tests need no network
  and no waiting.
- Background work starts in the lifespan of the app and stops with it.
- Keep freezer records, readings, maintenance decisions and automatic rollout attempts in
  the database so they survive a service restart.
- [Software rollouts](features/remote-software-installation.md#rollout-state) are
  the exception. They live in memory in `Rollouts`, shared by the API and the background
  worker within one app instance. No rollout tables or restart recovery are required.
- `create_app(settings, store_api=...)` is how the acceptance tests start the
  service; keep that signature.
- Timestamps are stored as Unix seconds in UTC and returned as ISO 8601.

## Limits

One process, no user accounts on the service itself, an unbounded readings table.
