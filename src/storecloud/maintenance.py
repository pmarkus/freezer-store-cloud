"""Approval of maintenance requests from service technicians (docs/store-api.md).

A freezer forwards every request to this service. The request is approved when its
technician pass holds and the request itself is well formed; otherwise it is rejected.
"""
import logging
import math
from collections.abc import Callable
from typing import Any

import httpx
import jwt

from storecloud.db import Database, MaintenanceDecision
from storecloud.storeapi import MaintenanceRequest, PassKey, StoreApi, StoreApiError

log = logging.getLogger(__name__)

# action -> the parameter it needs, its type and its allowed range (docs/store-api.md)
ACTIONS = {
    "set_setpoint": ("setpoint_c", (int, float), (-30.0, -12.0)),
    "defrost": ("duration_minutes", (int,), (5, 60)),
}
REQUIRED_CLAIMS = ["iss", "aud", "sub", "iat", "exp", "jti"]
# Freezer and handheld clocks drift; a pass may be this many seconds early or late.
LEEWAY_SECONDS = 30
# The service desk issues passes that live 15 minutes; anything much longer is not one of its passes.
MAX_LIFETIME_SECONDS = 3600
# The key is refetched this often, and at most this often when a pass fails its signature (rotation).
KEY_MAX_AGE_SECONDS = 3600
KEY_REFETCH_COOLDOWN_SECONDS = 60


class Rejected(Exception):
    """The request must not be carried out; the message is the reason given to the store."""


class PassChecker:
    """Checks technician passes (JSON Web Tokens issued by the service desk) against the store's key.

    Only the algorithm of the key counts; the token header is not trusted to choose it."""

    def __init__(self, key: PassKey, clock: Callable[[], float]):
        self.key, self.clock = key, clock

    def claims(self, token: str) -> dict[str, Any]:
        try:
            claims = jwt.decode(
                token, self.key.public_key_pem,
                algorithms=[self.key.algorithm],
                audience=self.key.audience,
                issuer=self.key.issuer,
                options={"require": REQUIRED_CLAIMS, "verify_exp": False, "verify_iat": False},
            )
        except jwt.InvalidSignatureError:
            raise
        except jwt.PyJWTError as error:
            raise Rejected(f"technician pass not accepted: {error}") from error
        self._check_times(claims)
        if not isinstance(claims["sub"], str) or not claims["sub"].strip():
            raise Rejected("technician pass names no technician")
        return claims

    def _check_times(self, claims: dict[str, Any]) -> None:
        exp, iat = claims["exp"], claims["iat"]
        if not all(_is_number(value) for value in (exp, iat)):
            raise Rejected("technician pass has bad times")
        now = self.clock()
        if now > exp + LEEWAY_SECONDS:
            raise Rejected("technician pass has expired")
        if iat > now + LEEWAY_SECONDS:
            raise Rejected("technician pass is issued in the future")
        if exp < iat or exp - iat > MAX_LIFETIME_SECONDS:
            raise Rejected("technician pass has an unacceptable lifetime")


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def check_action(request: MaintenanceRequest) -> None:
    """The request names a known action, and carries exactly the parameter that action needs,
    of its type and within its range."""
    spec = ACTIONS.get(request.action)
    if spec is None:
        raise Rejected(f"unknown action {request.action!r}")
    parameter, kinds, (low, high) = spec
    if set(request.params) != {parameter}:
        raise Rejected(f"{request.action} takes exactly {parameter!r}")
    value = request.params[parameter]
    if isinstance(value, bool) or not isinstance(value, kinds) or not _is_number(value):
        raise Rejected(f"{request.action} needs a number in {parameter!r}")
    if not low <= value <= high:
        raise Rejected(f"{parameter} must be between {low:g} and {high:g}")


class Approver:
    """Decides the pending maintenance requests of the store. Fails closed: a request is
    approved only when every check passes."""

    def __init__(self, api: StoreApi, db: Database, clock: Callable[[], float]):
        self.api, self.db, self.clock = api, db, clock
        self._checker: PassChecker | None = None
        self._key_fetched_at = -math.inf

    def _fetch_key(self) -> PassChecker:
        checker = PassChecker(self.api.technician_pass_key(), self.clock)
        self._checker, self._key_fetched_at = checker, self.clock()
        return checker

    def _current_checker(self) -> PassChecker:
        if self._checker is None or self.clock() - self._key_fetched_at >= KEY_MAX_AGE_SECONDS:
            return self._fetch_key()
        return self._checker

    def technician(self, token: str) -> str:
        """The technician named by a valid pass. A pass that fails its signature may mean the
        service desk rotated its key: the key is refetched, at most once per cooldown."""
        try:
            return self._current_checker().claims(token)["sub"]
        except jwt.InvalidSignatureError:
            if self.clock() - self._key_fetched_at < KEY_REFETCH_COOLDOWN_SECONDS:
                raise Rejected("technician pass not accepted: bad signature") from None
            return self._fetch_key().claims(token)["sub"]

    def decide(self, request: MaintenanceRequest) -> MaintenanceDecision:
        technician, decision, reason = None, "approve", None
        try:
            technician = self.technician(request.technician_pass)
            check_action(request)
            if self.db.freezer(request.freezer_id) is None:
                raise Rejected(f"unknown freezer {request.freezer_id!r}")
        except Rejected as rejected:
            decision, reason = "reject", str(rejected)[:200]
        except (StoreApiError, httpx.HTTPError):
            raise   # the key could not be fetched: leave the request pending for the next pass
        except Exception:  # noqa: BLE001 - any unexpected failure must reject, never approve
            log.exception("checking maintenance request %s failed", request.id)
            decision, reason = "reject", "request could not be checked"
        return MaintenanceDecision(
            request_id=request.id, freezer_id=request.freezer_id, action=request.action, params=request.params,
            technician=technician, decision=decision, reason=reason, decided_at=self.clock(),
        )

    def run_once(self) -> int:
        """Decides every pending request. Returns how many were decided."""
        decided = 0
        for request in self.api.maintenance_requests("pending"):
            decision = self.decide(request)
            try:
                self.api.decide(request.id, decision.decision, decision.reason)
            except StoreApiError as error:
                if error.code == "already_decided":   # expired or decided meanwhile
                    continue
                raise
            self.db.save_decision(decision)
            log.info("maintenance request %s on %s: %s %s", request.id, request.freezer_id,
                     decision.decision, decision.reason or "")
            decided += 1
        return decided
