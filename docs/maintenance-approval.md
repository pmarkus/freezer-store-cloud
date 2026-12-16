# Approval of maintenance requests

Freezers with software 2.0.0 or newer forward every maintenance request from a service
technician to this service, which approves or rejects it (`docs/store-api.md`). This page
says what the service checks, what it does when a check cannot be made, what it does not
protect against, and how to review past decisions. The code is `src/storecloud/maintenance.py`.

## Rule

A request is **approved only when every check passes**. Any other outcome is a rejection
with a reason, which the store receives. If the service cannot make a check, for example
because the store's key cannot be read, the request is left pending and the next pass tries
again. A request nobody decides within 90 seconds expires and is not carried out.

Unsigned technician passes are never accepted. This is a decision, not a setting: do not
re-enable them.

## What is checked

### The technician pass

The pass is a JSON Web Token issued by the service desk to one technician for one store.

| Check | Rule |
|---|---|
| Signature | Made with the store's key from `GET /technician-pass-key`, using that key's algorithm (`EdDSA`). The algorithm is taken from the key, never from the token header, so unsigned tokens and tokens signed with a shared secret are refused. |
| Issuer | `iss` is the issuer of the key (`service-desk`). |
| Audience | `aud` is this store (the audience of the key). |
| Required claims | `iss`, `aud`, `sub`, `iat`, `exp` and `jti` must all be present. |
| Expiry | `exp` may be at most 30 seconds in the past, to allow for clock drift. |
| Issue time | `iat` may be at most 30 seconds in the future. |
| Lifetime | `exp` minus `iat` must not be negative and must be at most one hour. |
| Times | `exp` and `iat` must be finite numbers, not booleans. |
| Technician | `sub` is a non-empty string. It is recorded with the decision. |

### The request

| Action | Parameters | Allowed values |
|---|---|---|
| `set_setpoint` | exactly `setpoint_c` | a finite number from −30.0 to −12.0 °C |
| `defrost` | exactly `duration_minutes` | an integer from 5 to 60 minutes |

The action must be one of these two. Extra or missing parameters are refused. Booleans,
non-numbers, NaN and infinities are refused, and a floating-point value for `defrost` is
refused. The freezer named by the request must be one the service knows.

## Keys

- The store's key is fetched on first use and then cached for one hour.
- When a pass fails its signature, the key may have been rotated. The service refetches it
  and checks again, but at most once per minute, so a flood of bad passes cannot make it
  call the store API more often than that. The bad pass is rejected either way.
- If the key cannot be fetched, the request stays pending. Nothing is approved without a key.

## Fail closed

- Every failed check rejects the request with its reason (up to 200 characters).
- An unexpected error while checking a request rejects it with `request could not be checked`.
  Nothing approves a request on an error.
- A failure to reach the store API while deciding leaves the request pending for the next pass.

## Known limits

These are known and accepted for now. They are open for review.

- **Replay across requests.** A pass may serve several requests, because a technician makes
  several requests on one visit. A pass is valid until its `exp`, and the service does not
  record which passes it has used (`jti` is required but not tracked). A stolen pass can
  therefore be used for in-range requests until it expires. The ranges above still bound
  what it can do. An optional per-pass rate cap is a possible follow-up.
- **Audience list.** The check is made by the JWT library, which accepts an `aud` list when
  it contains this store's id. A pass for several stores is therefore accepted here. The
  service desk should issue passes with a single `aud`. Requiring exact equality is a possible
  follow-up.
- **Empty `jti`.** `jti` must be present but an empty string is accepted. Harmless while
  `jti` is not tracked; requiring a non-empty string is a possible follow-up.

## Service desk procedure

Technicians on a paper work order (no pass from the app) are not approved automatically.

- For a paper visit, the service desk issues a **normal signed, short-lived pass** for that
  technician and that store, as for any other visit. The pass is checked like any other.
- If the service desk cannot issue a pass, a person decides the visit **outside the automatic
  approver**. The service does not approve it, and no unsigned pass is accepted.

## Operator: reviewing past decisions

Review is read-only. Use the service's HTTP API:

```bash
curl -s "http://localhost:8000/maintenance-requests?limit=500"
```

Each entry shows the request, freezer, action, parameters, technician, decision, reason and
time. Look for **approvals** with parameters outside the ranges above (for example a
`setpoint_c` above −12.0 or a `duration_minutes` outside 5 to 60) on freezers with software
2.0.0 or newer.

The list does not record the software version of the freezer at the time of the decision.
To check whether a freezer had software 2.0.0 or newer, use `GET /freezers` (its current
`software_version`) or the store's own records. Report any suspicious approval to the team
and keep the database file for investigation.

## Deploying a change to this approval code

The checks run in the service, so a change takes effect only when the service runs the new
code:

1. Pull the merged `main`: `git pull`.
2. Rebuild and restart the service: `make docker`. Stop any older instance first.

`GET /health` returns `{"status": "ok"}` once the service is up. It does not show the
version, so confirm the rebuild from the image you ran (`make docker` builds it from the
checkout you pulled).
