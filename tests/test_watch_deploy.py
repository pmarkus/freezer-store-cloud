"""Auto-deploy poller (scripts/watch-deploy.sh): shell logic tested in a temp repo pair, no docker."""
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "watch-deploy.sh"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(cwd, name):
    (cwd / name).write_text(name)
    git(cwd, "add", name)
    git(cwd, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", name)
    return git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path):
    """A bare origin with main, and a clone of it on main (the checkout the poller runs in)."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    commit(seed, "a.txt")
    git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "-q", "origin", "main")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    return seed, clone, origin


def counter_cmd(tmp_path, exit_code=0):
    """A deploy stub: appends a line to deploys.log and exits with exit_code."""
    log = tmp_path / "deploys.log"
    stub = tmp_path / "deploy.sh"
    stub.write_text(f"#!/bin/sh\necho deployed >> '{log}'\nexit {exit_code}\n")
    stub.chmod(0o755)
    return str(stub), log


def run_once(clone, deploy_cmd, **extra):
    env = {**os.environ, "WATCH_ONCE": "1", "WATCH_DEPLOY_CMD": deploy_cmd, **extra}
    return subprocess.run([str(SCRIPT)], cwd=clone, env=env, capture_output=True, text=True, timeout=30)


def deploy_count(log):
    return len(log.read_text().splitlines()) if log.exists() else 0


def test_no_change_means_no_deploy(repos, tmp_path):
    _, clone, _ = repos
    cmd, log = counter_cmd(tmp_path)
    result = run_once(clone, cmd)
    assert result.returncode == 0, result.stdout + result.stderr
    assert deploy_count(log) == 0
    assert "unchanged" in result.stdout


def test_new_commit_means_one_deploy(repos, tmp_path):
    seed, clone, origin = repos
    cmd, log = counter_cmd(tmp_path)
    new = commit(seed, "b.txt")
    git(seed, "push", "-q", "origin", "main")
    result = run_once(clone, cmd)
    assert result.returncode == 0, result.stdout + result.stderr
    assert deploy_count(log) == 1
    assert f"deployed {new}" in result.stdout


def test_failed_deploy_is_not_retried_without_new_commit(repos, tmp_path):
    """In the running loop a failed deploy is attempted once; further checks of the same SHA do nothing."""
    seed, clone, _ = repos
    cmd, log = counter_cmd(tmp_path, exit_code=3)
    commit(seed, "b.txt")
    git(seed, "push", "-q", "origin", "main")
    env = {**os.environ, "WATCH_INTERVAL": "1", "WATCH_DEPLOY_CMD": cmd}
    proc = subprocess.Popen([str(SCRIPT)], cwd=clone, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    time.sleep(3.5)  # about four checks
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=10)
    assert deploy_count(log) == 1
    assert out.count("action: deploy") == 1
    assert "already failed" in out


def test_failed_deploy_retried_on_new_commit(repos, tmp_path):
    seed, clone, _ = repos
    cmd, log = counter_cmd(tmp_path, exit_code=3)
    commit(seed, "b.txt")
    git(seed, "push", "-q", "origin", "main")
    run_once(clone, cmd)
    commit(seed, "c.txt")
    git(seed, "push", "-q", "origin", "main")
    run_once(clone, cmd)
    assert deploy_count(log) == 2


def test_refuses_dirty_checkout(repos, tmp_path):
    _, clone, _ = repos
    cmd, log = counter_cmd(tmp_path)
    (clone / "dirty.txt").write_text("x")
    result = run_once(clone, cmd)
    assert result.returncode == 2
    assert "dirty" in result.stdout + result.stderr
    assert deploy_count(log) == 0


def test_refuses_non_default_branch(repos, tmp_path):
    _, clone, _ = repos
    cmd, log = counter_cmd(tmp_path)
    git(clone, "checkout", "-q", "-b", "feature")
    result = run_once(clone, cmd)
    assert result.returncode == 2
    assert "not the default branch" in result.stdout + result.stderr
    assert deploy_count(log) == 0


def test_refuses_non_fast_forward(repos, tmp_path):
    seed, clone, origin = repos
    cmd, log = counter_cmd(tmp_path)
    # Rewrite origin/main so the running commit is no longer an ancestor of it.
    git(seed, "reset", "-q", "--hard", "HEAD~0")
    git(seed, "checkout", "-q", "--orphan", "rewritten")
    new = commit(seed, "other.txt")
    git(seed, "push", "-q", "--force", "origin", "rewritten:main")
    result = run_once(clone, cmd)
    assert result.returncode == 0
    assert "not a fast-forward" in result.stdout
    assert deploy_count(log) == 0
    assert new  # sanity


def test_deploy_command_is_not_evaluated(repos, tmp_path):
    seed, clone, _ = repos
    marker = tmp_path / "pwned"
    commit(seed, "b.txt")
    git(seed, "push", "-q", "origin", "main")
    # Shell metacharacters in WATCH_DEPLOY_CMD must not run; the words are passed as arguments.
    result = run_once(clone, f"true; touch {marker}")
    assert not marker.exists()
    assert "deploy of" in result.stdout and "failed" in result.stdout


def run_forever(clone, deploy_cmd, sig):
    env = {**os.environ, "WATCH_INTERVAL": "1", "WATCH_DEPLOY_CMD": deploy_cmd}
    proc = subprocess.Popen([str(SCRIPT)], cwd=clone, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    time.sleep(1.5)
    proc.send_signal(sig)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise
    return proc


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_signals_end_the_poller(repos, tmp_path, sig):
    _, clone, _ = repos
    cmd, _ = counter_cmd(tmp_path)
    proc = run_forever(clone, cmd, sig)
    assert proc.returncode is not None
    assert proc.returncode != 0
    assert "stopping on signal" in proc.stdout.read()
