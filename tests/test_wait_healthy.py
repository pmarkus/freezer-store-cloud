"""Deploy health wait (scripts/wait-healthy.sh): stubbed docker and curl, short timeouts, no Docker."""
import os
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "wait-healthy.sh"


def stub(path: Path, body: str) -> str:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def fake(tmp_path):
    """curl answers /health once the counter file says the service is up; docker reports the state
    in $STATE. CURL_UP_AFTER = number of failed curl calls before success (default: never)."""
    calls = tmp_path / "curl.calls"
    curl = stub(tmp_path / "curl", (
        f"echo x >> '{calls}'\n"
        f"n=$(wc -l < '{calls}')\n"
        'up_after="${CURL_UP_AFTER:-999999}"\n'
        '[ "$n" -gt "$up_after" ]\n'
    ))
    docker = stub(tmp_path / "docker", 'echo "${STATE:-running}"\n')
    return {"curl": curl, "docker": docker, "calls": calls}


def run(fake, **env):
    base = {
        **os.environ, "CURL": fake["curl"], "DOCKER": fake["docker"],
        "CONTAINER": "storecloud", "PORT": "8000", "DEPLOY_POLL": "0.05",
    }
    base.update({k: str(v) for k, v in env.items()})
    return subprocess.run([str(SCRIPT)], env=base, capture_output=True, text=True, timeout=30)


def calls(fake) -> int:
    return len(fake["calls"].read_text().splitlines()) if fake["calls"].exists() else 0


def test_answers_at_once(fake):
    result = run(fake, CURL_UP_AFTER=0, DEPLOY_TIMEOUT=5)
    assert result.returncode == 0, result.stderr
    assert calls(fake) == 1


def test_waits_while_starting_and_returns_when_healthy(fake):
    result = run(fake, CURL_UP_AFTER=5, DEPLOY_TIMEOUT=10)
    assert result.returncode == 0, result.stderr
    assert calls(fake) == 6


def test_times_out_when_never_healthy(fake):
    started = time.monotonic()
    result = run(fake, DEPLOY_TIMEOUT=1)
    assert result.returncode == 1
    assert "no answer on /health after 1s" in result.stderr
    assert 0.9 <= time.monotonic() - started < 5, "gave up too early or too late"
    assert calls(fake) > 1


def test_default_timeout_is_30_minutes(fake):
    """The default is read from the script itself so the documented value is checked."""
    text = SCRIPT.read_text()
    assert 'DEPLOY_TIMEOUT="${DEPLOY_TIMEOUT:-1800}"' in text


@pytest.mark.parametrize("state", ["exited", "dead", "restarting"])
def test_stopped_container_fails_at_once(fake, state):
    started = time.monotonic()
    result = run(fake, STATE=state, DEPLOY_TIMEOUT=600)
    assert result.returncode == 2
    assert f"is {state}" in result.stderr
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("name,value", [("DEPLOY_TIMEOUT", "soon"), ("DEPLOY_POLL", "-1")])
def test_rejects_bad_numbers(fake, name, value):
    result = run(fake, **{name: value})
    assert result.returncode == 2
    assert name in result.stderr
