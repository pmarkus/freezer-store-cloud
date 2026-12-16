# Software rollouts

A rollout is one decision by an operator to bring a set of freezers to one software
version. The service carries it out in the background: each pass of the worker sends the install
command to the freezers still `pending` and follows the installs the store reports.
The dashboard shows its progress. The feature request is in
`docs/features/remote-software-installation.md`; this page describes what the service
does now.

For the parts of the service and the worker loop, see `docs/architecture.md`. For the
store API calls a rollout makes, see `docs/store-api.md`.

## Using a rollout

1. Open the dashboard (`make dev` or `make run`, see `README.md`). The freezer list shows
   the software version of each freezer, and the summary counts the versions in use.
2. Choose the installable version from the list. Leave the freezers empty to cover every
   freezer that does not run that version yet, or pick some of them.
3. Start the rollout. The dashboard opens the rollout view.
4. The rollout view lists every freezer of the rollout with its state. It refreshes every
   2 seconds while the rollout is running.

Only one rollout can run at a time. Starting another one while a rollout is `running`
is refused.

## Freezer states

Each freezer of a rollout has one state:

| State | Meaning |
|---|---|
| `pending` | Not sent yet. The install command has not been accepted. |
| `downloading` | The freezer fetches the software (`downloading` in the store API). |
| `installing` | The freezer installs and restarts (`installing` in the store API). |
| `installed` | Done. The freezer runs the new version. |
| `failed` | The freezer will not install this version in this rollout (see below). |

`downloading` and `installing` are the store API's install states, as reported for the
install the service started on that freezer (`docs/store-api.md`). A store install that
ends in `failed` also makes the freezer `failed`.

A freezer that answers `install_in_progress` (busy with another install) stays `pending`
and is tried again on a later pass; it is not counted as a failed attempt. A freezer that
answers `already_installed` is marked `installed`. Other failed install commands (network
errors, store errors) are retried; after 5 such attempts the freezer becomes `failed`. A
freezer the store refuses for good (unknown version or freezer) also becomes `failed` at
once. A freezer that is no longer in the store becomes `failed`.

The HTTP API shows the state of each freezer, not the reason. The reason is kept in
memory by the service and is not shown yet.

## Rollout states

- `running`: at least one freezer is not yet `installed` or `failed`.
- `completed`: every freezer is `installed`.
- `failed`: every freezer has finished and at least one is `failed`.

`created_at` and `finished_at` are UTC times. `finished_at` is empty while the rollout
runs.

## Where the state lives

Rollouts are kept in memory, not in the database (see the design rules in
`docs/architecture.md`). They are shared by the HTTP API and the background worker of one
running service. A restart empties the rollout list. Software already installed on a
freezer stays installed; the service does not resume or restore interrupted rollouts.

## HTTP calls

The calls are listed in `docs/architecture.md`. The rollout ones:

| Call | Answers |
|---|---|
| `POST /rollouts` with `{"version": "2.0.0", "freezer_ids": [...]}` | `201` with the rollout. `freezer_ids` is optional; by default every freezer not on the version. |
| `GET /rollouts` | All rollouts, newest first |
| `GET /rollouts/{id}` | One rollout, or `404` |

`POST /rollouts` answers `404` when the version is not installable, `422` when a freezer
id is unknown, and `409` when another rollout is running.

## Items of concern

- The feature request lists `pending` → `sent` → `downloading` → `installing` →
  `installed`. The implementation has no `sent` state: once the store accepts the install
  command, the freezer takes the store's state (`downloading` or `installing`). The
  `failed` freezer state and the `failed` rollout state are not in the feature request
  either. This page documents the implementation; the team should confirm `failed` is
  wanted or update the request.
- The `failed` reason is not exposed by the API, although the feature request does not
  require it. Confirm whether it should be shown.
