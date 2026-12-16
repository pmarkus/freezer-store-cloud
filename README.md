# Store cloud

The cloud service of one store. It watches the store's ten freezers, keeps their
temperature history, decides maintenance requests from service technicians and shows
it all on a dashboard.

The freezers are reached through the **store API** (`docs/store-api.md`). The service
calls that API; nothing needs to reach the service from outside, so it runs on your
own machine.

```
freezers  <──>  store API (hosted)  <── HTTPS ──  store cloud (this repo)  ──>  dashboard
```

## Quick start

Needs Python 3.11 or newer.

```bash
make install
make test
```

### With the fake store (no network)

```bash
make dev
```

Starts a stand-in for the store API on port 8100 and the service on
<http://localhost:8000>. The fake store has ten freezers that behave like the real
ones, and a technician who asks for maintenance on freezers with software 2.x.

### With your real store

Copy `.env.example` to `.env` and fill in the store endpoint and token you got at
sign-up, then:

```bash
make run
```

### As a Docker image

Changes reach `main` as pull requests: the factory opens one, you review it and merge
it. Then pull the merged `main` and build and run the image on your own machine, with
the same `.env` as above:

```bash
git pull
make docker
```

`make docker` builds the image (`make image`, tagged `storecloud:local`) and runs it.
The dashboard is on <http://localhost:8000>. The volume keeps the temperature history
when you rebuild. Write the values in `.env` without quotes: Docker passes them on as
written.

| Variable | Default | Meaning |
|---|---|---|
| `STORE_API_URL` | the fake store | Store endpoint, e.g. `https://<host>/api/v1/stores/ica-kiruna` |
| `STORE_API_TOKEN` | `dev-token` | Bearer token of the store |
| `DATABASE_URL` | `sqlite:///storecloud.db` | Where the service keeps its data |
| `POLL_INTERVAL_SECONDS` | `5` | How often the store API is read |
| `OFFLINE_AFTER_SECONDS` | `30` | A freezer not seen for this long counts as offline |
| `ALARM_ABOVE_C` | `-15` | Warmer than this is an alarm |
| `DEFROST_ALARM_ABOVE_C` | `0` | The alarm limit while a freezer defrosts |
| `AUTO_ROLLOUT` | `false` | `true` starts a rollout by itself when the store offers newer software (see `docs/rollouts.md`) |

Maintenance requests from technicians are approved only with a valid technician pass
(signed by the store's service desk key, for this store, within its validity) and a
request within the freezer manual's ranges (setpoint −30 to −12 °C, defrost 5 to 60
minutes). Everything else is rejected, and so is any request the service cannot check.
See [`docs/maintenance-approval.md`](docs/maintenance-approval.md) for the checks, the
known limits, the service desk procedure for paper work orders and how to review past
decisions.

Software rollouts are started with `POST /rollouts` (`{"version": "2.0.0"}`) and kept
in memory: a restart empties the rollout list, and installs already sent keep running
on the freezers. With `AUTO_ROLLOUT=true` the service starts a rollout itself for a newer
version than any freezer runs, once per version; see [`docs/rollouts.md`](docs/rollouts.md#automatic-rollouts).

Keep the SQLite database on local storage. Write-ahead logging (WAL) lets the
background worker commit a sync while the dashboard reads the previous snapshot.
Keep the `-wal` and `-shm` files alongside the database while it is open.

## Commands

| Command | Does |
|---|---|
| `make install` | Creates `.venv` and installs the project with dev tools |
| `make test` | Unit tests |
| `make lint` | Ruff |
| `make acceptance` | Acceptance tests: the running service against the fake store, in one process |
| `make dev` | Fake store and service together |
| `make run` | Service against the store in `.env` |
| `make deploy` | Admin on the host: pull `main`, test, build, replace the container `storecloud` |
| `make watch` | Foreground poller: runs `make deploy` when `origin`'s default branch gets a new commit |

None of them needs Docker or a network.

### Watch for new commits (admin)

`make watch` runs `scripts/watch-deploy.sh` in the foreground. Every `WATCH_INTERVAL` seconds
(default 10) it runs `git ls-remote origin` on the default branch and, when the remote SHA is a
fast-forward of the running one, runs `make deploy`. Ctrl-C or closing the terminal stops it;
nothing is daemonised. It refuses to start on a dirty checkout or on a branch other than the
default. A failed deploy keeps the old service; the poller retries only when origin gets a new
commit. Settings: `WATCH_INTERVAL`, and `WATCH_DEPLOY_CMD` (default `make deploy`, split on
whitespace, never evaluated by a shell). `WATCH_ONCE=1` checks once and exits.
Tests: `tests/test_watch_deploy.py` (temp git repos, stub deploy command, no Docker), and
`tests/test_wait_healthy.py` (stub `docker` and `curl`, short timeouts).

### Deploy on the host (admin)

`make deploy` pulls `main` (fast-forward only), runs `make test lint` and builds the image
tagged with the git SHA and `storecloud:local`. It then replaces the container `storecloud`
(detached, `--restart unless-stopped`, `.env`, volume `storecloud-data`, port 8000) and waits
for `GET /health`. The old container gets `STOP_TIMEOUT` seconds (default 30) to stop before it is
killed. The wait lasts up to `DEPLOY_TIMEOUT` seconds (default 1800, 30 minutes): it returns as
soon as `/health` answers (polled every 2 seconds by `scripts/wait-healthy.sh`), and fails at once
if the new container exits or crash-loops (state `restarting`). If the new container does not answer in time, it prints the logs,
restarts the previous image (`storecloud:previous`) and exits non-zero. `GET /summary` reports the
running SHA as `version`. The `.env` contents are never printed.

Example: `make deploy DEPLOY_TIMEOUT=600 STOP_TIMEOUT=60`. The watcher's `WATCH_INTERVAL` is not
affected by these settings; a deploy that runs longer than one interval is not overlapped, because
the watcher waits for the deploy command to finish before its next check.

## Acceptance tests

`acceptance/` describes behaviour through the HTTP API of the service only.

- `test_baseline.py` passes today and must keep passing.
- `test_rollout.py` belongs to the feature in
  `docs/features/remote-software-installation.md`. It passes; the feature is built.

The fake store runs with short timings (an install takes about half a second), so a
working rollout finishes in a few seconds. A test waiting on a rollout gives up as soon
as nothing about it has changed for 3 seconds (its state, the freezers' states,
attempts and errors, and the install commands the store has received), and at the
latest after its timeout. A stuck rollout therefore fails in seconds instead of
minutes. On a very slow machine, raise the window with `ACCEPTANCE_STALL_SECONDS=10
make acceptance`.

## Documentation

- `docs/store-api.md`: the store API (fixed).
- `docs/architecture.md`: how the service is built, its HTTP API, design rules.
- `docs/maintenance-approval.md`: how maintenance requests are approved, and how to review them.
- `docs/rollouts.md`: software rollouts, as the service carries them out today.
- `docs/energy.md`: the energy screen and `GET /energy`.
- `docs/features/`: features asked for.
