"""Approval of maintenance requests."""
import base64
import hashlib
import hmac
import json
import math
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from storecloud import maintenance
from storecloud.storeapi import MaintenanceRequest, StoreApiError


def test_request_with_a_good_pass_is_approved_and_carried_out(worker, client, store):
    request = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0})
    worker.run_once()
    assert store.maintenance_requests("approved")[0].id == request.id
    assert store.freezers["frys-01"].setpoint_c == -21.0
    (decision,) = client.get("/maintenance-requests").json()
    assert (decision["request_id"], decision["decision"], decision["technician"], decision["reason"]) == (
        request.id, "approve", "tech-0417", None)


def test_defrost_request_is_approved(worker, store):
    store.enqueue_request("frys-02", "defrost", {"duration_minutes": 20})
    worker.run_once()
    assert store.freezer_state("frys-02").defrosting is True


def test_pass_signed_by_someone_else_is_rejected(worker, client, store):
    forged = jwt.encode({"iss": "service-desk", "aud": store.id, "sub": "tech-0001", "exp": int(store.clock()) + 900},
                        Ed25519PrivateKey.generate(), algorithm="EdDSA")
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=forged)
    worker.run_once()
    assert store.maintenance_requests("rejected") and store.freezers["frys-01"].setpoint_c == -18.0
    (decision,) = client.get("/maintenance-requests").json()
    assert decision["decision"] == "reject" and "pass" in decision["reason"]


def test_pass_from_another_issuer_or_garbage_is_rejected(worker, store):
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20}, technician_pass=store.mint_pass(iss="x"))
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20}, technician_pass="not-a-pass")
    worker.run_once()
    assert len(store.maintenance_requests("rejected")) == 2


def test_malformed_request_is_rejected(worker, store):
    store.enqueue_request("frys-01", "open_door", {})
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": "cold"})
    store.enqueue_request("frys-01", "defrost", {})
    worker.run_once()
    assert len(store.maintenance_requests("rejected")) == 3


def test_each_request_is_decided_once(worker, client, store):
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20})
    worker.run_once()
    worker.run_once()
    assert len(client.get("/maintenance-requests").json()) == 1


# -- hardening of the approval path -----------------------------------------------------
# Each of these must be rejected; the genuine-technician tests above still approve.



def make_pass(store, drop=(), **claims):
    """A pass signed with the store's key; `drop` removes claims, `claims` override them."""
    now = int(store.clock())
    payload = {"iss": "service-desk", "aud": store.id, "sub": "tech-0417", "iat": now - 30,
               "exp": now + 900, "jti": uuid.uuid4().hex} | claims
    for name in drop:
        payload.pop(name)
    return jwt.encode(payload, store._key, algorithm="EdDSA")


def last_decision(client):
    return client.get("/maintenance-requests").json()[0]


def request_of(action, params, freezer_id="frys-01"):
    return MaintenanceRequest.model_validate({
        "id": "mr-x", "freezer_id": freezer_id, "action": action, "params": params, "pass": "p",
        "status": "pending", "created_at": "2026-11-20T10:00:00Z", "expires_at": "2026-11-20T10:01:30Z"})


def test_unsigned_pass_is_rejected(worker, client, store):
    token = jwt.encode({"iss": "service-desk", "aud": store.id, "sub": "tech-0001",
                        "iat": int(store.clock()), "exp": int(store.clock()) + 900, "jti": "a"},
                       None, algorithm="none")
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20}, technician_pass=token)
    worker.run_once()
    assert last_decision(client)["decision"] == "reject"


def test_pass_signed_with_the_public_key_as_hmac_secret_is_rejected(worker, client, store):
    """The algorithm comes from the store's key only: an HS256 pass keyed with the public key is refused."""
    def b64(data: bytes) -> bytes:
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    now = int(store.clock())
    header = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = b64(json.dumps({"iss": "service-desk", "aud": store.id, "sub": "tech-0001",
                           "iat": now, "exp": now + 900, "jti": "a"}).encode())
    public = store.pass_key().public_key_pem.encode()
    signature = b64(hmac.new(public, header + b"." + body, hashlib.sha256).digest())
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                          technician_pass=(header + b"." + body + b"." + signature).decode())
    worker.run_once()
    assert last_decision(client)["decision"] == "reject"


@pytest.mark.parametrize("offset, approved", [(-10, True), (-120, False)])
def test_expired_pass_is_rejected_beyond_a_small_leeway(worker, client, store, offset, approved):
    exp = int(store.clock()) + offset
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                          technician_pass=make_pass(store, exp=exp, iat=exp - 900))
    worker.run_once()
    assert last_decision(client)["decision"] == ("approve" if approved else "reject")


@pytest.mark.parametrize("offset, approved", [(10, True), (120, False)])
def test_pass_issued_in_the_future_is_rejected(worker, client, store, offset, approved):
    iat = int(store.clock()) + offset
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                          technician_pass=make_pass(store, iat=iat, exp=iat + 900))
    worker.run_once()
    assert last_decision(client)["decision"] == ("approve" if approved else "reject")


def test_pass_with_absurd_lifetime_is_rejected(worker, client, store):
    now = int(store.clock())
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                          technician_pass=make_pass(store, iat=now, exp=now + 10 * 365 * 86400))
    worker.run_once()
    assert last_decision(client)["decision"] == "reject"


@pytest.mark.parametrize("claim", ["exp", "iat", "sub", "jti", "iss", "aud"])
def test_pass_missing_a_required_claim_is_rejected(worker, client, store, claim):
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                          technician_pass=make_pass(store, drop=[claim]))
    worker.run_once()
    assert last_decision(client)["decision"] == "reject"


def test_pass_for_another_store_is_rejected(worker, client, store):
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                          technician_pass=make_pass(store, aud="ica-annan"))
    worker.run_once()
    assert last_decision(client)["decision"] == "reject"


@pytest.mark.parametrize("sub", ["", "   ", 7, None])
def test_pass_without_a_technician_is_rejected(worker, client, store, sub):
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                          technician_pass=make_pass(store, sub=sub))
    worker.run_once()
    assert last_decision(client)["decision"] == "reject"


@pytest.mark.parametrize("params", [{"setpoint_c": -30.0}, {"setpoint_c": -12.0}, {"setpoint_c": -18}])
def test_setpoint_within_range_is_approved(params):
    assert maintenance.check_action(request_of("set_setpoint", params)) is None


@pytest.mark.parametrize("params", [
    {"setpoint_c": -30.5}, {"setpoint_c": -11.5}, {"setpoint_c": 0.0}, {"setpoint_c": math.nan},
    {"setpoint_c": math.inf}, {"setpoint_c": -math.inf}, {"setpoint_c": True}, {"setpoint_c": "-20"},
    {"setpoint_c": -20.0, "extra": 1}, {},
])
def test_setpoint_out_of_range_or_malformed_is_rejected(params):
    with pytest.raises(maintenance.Rejected):
        maintenance.check_action(request_of("set_setpoint", params))


@pytest.mark.parametrize("params", [{"duration_minutes": 5}, {"duration_minutes": 60}, {"duration_minutes": 20}])
def test_defrost_within_range_is_approved(params):
    assert maintenance.check_action(request_of("defrost", params)) is None


@pytest.mark.parametrize("params", [
    {"duration_minutes": 4}, {"duration_minutes": 61}, {"duration_minutes": 20.0},
    {"duration_minutes": 20.5}, {"duration_minutes": True}, {"duration_minutes": math.nan},
    {"duration_minutes": math.inf}, {"duration_minutes": 20, "extra": "x"}, {"duration_minutes": -1},
])
def test_defrost_out_of_range_or_malformed_is_rejected(params):
    with pytest.raises(maintenance.Rejected):
        maintenance.check_action(request_of("defrost", params))


def test_pass_signed_with_a_rotated_key_is_approved_after_the_key_is_refetched(worker, client, store, clock):
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20})
    worker.run_once()
    clock.advance(61)
    store._key = Ed25519PrivateKey.generate()          # the service desk rotates its key
    store.enqueue_request("frys-02", "defrost", {"duration_minutes": 20})   # signed with the new key
    worker.run_once()
    assert last_decision(client)["decision"] == "approve"


def test_key_is_refetched_when_older_than_an_hour(worker, store, clock, api):
    calls = []
    fetch = api.technician_pass_key
    api.technician_pass_key = lambda: (calls.append(1), fetch())[1]
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20})
    worker.run_once()
    clock.advance(3599)
    store.enqueue_request("frys-02", "defrost", {"duration_minutes": 20})
    worker.run_once()
    assert len(calls) == 1
    clock.advance(2)
    store.enqueue_request("frys-03", "defrost", {"duration_minutes": 20})
    worker.run_once()
    assert len(calls) == 2


def test_forged_passes_do_not_refetch_the_key_each_time(worker, store, clock, api):
    calls = []
    fetch = api.technician_pass_key
    api.technician_pass_key = lambda: (calls.append(1), fetch())[1]
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20})
    worker.run_once()
    for freezer in ("frys-02", "frys-03", "frys-04"):
        store.enqueue_request(freezer, "defrost", {"duration_minutes": 20},
                              technician_pass=jwt.encode({"iss": "service-desk", "aud": store.id, "sub": "x",
                                                          "iat": int(clock()), "exp": int(clock()) + 900,
                                                          "jti": "f"}, Ed25519PrivateKey.generate(),
                                                         algorithm="EdDSA"))
    worker.run_once()
    assert len(calls) == 1          # forged passes do not hammer the store API for a new key
    assert len(store.maintenance_requests("rejected")) == 3


def test_key_fetch_failure_leaves_request_undecided(worker, client, store, api):
    def down():
        raise StoreApiError(503, "unavailable", "store API down")
    api.technician_pass_key = down
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20})
    worker.run_once()
    assert store.maintenance_requests("pending") and not store.maintenance_requests("approved")
    assert client.get("/maintenance-requests").json() == []


def test_unexpected_error_while_checking_rejects(worker, client, store, monkeypatch):
    def broken(request):
        raise RuntimeError("bug")
    monkeypatch.setattr(maintenance, "check_action", broken)
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20})
    worker.run_once()
    assert last_decision(client)["decision"] == "reject"
    assert store.freezers["frys-01"].defrost_until == 0.0


def test_one_pass_may_serve_several_requests(worker, store):
    token = store.mint_pass()
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20}, technician_pass=token)
    store.enqueue_request("frys-02", "defrost", {"duration_minutes": 20}, technician_pass=token)
    worker.run_once()
    assert len(store.maintenance_requests("approved")) == 2
