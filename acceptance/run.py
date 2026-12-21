"""Build and run the offline MVP acceptance against the production image."""

import base64
import json
import os
import secrets
import subprocess
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PHASES = ("search", "import", "report", "cancel")
LIMIT_BYTES = 512_000_000


def docker(*args, capture=True, **kwargs):
    return subprocess.run(
        ("docker", *args),
        cwd=REPO,
        check=True,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        **kwargs,
    ).stdout


def verify_logs(logs, seed, key):
    assert seed not in logs and key not in logs, "Synthetic secret found in Docker logs"
    entries = [json.loads(line) for line in logs.splitlines() if line.startswith("{")]
    scoped = [entry for entry in entries if entry.get("migration_id") == 1]
    assert any(entry["event"] == "migration_created" for entry in scoped)
    assert {"MATCHING", "PAUSED", "IMPORTING", "COMPLETED"} <= {
        entry["status"] for entry in scoped if "status" in entry
    }
    assert {"spotify_rate_limited", "spotify_quota_exceeded"} <= {
        entry["reason"] for entry in scoped if "reason" in entry
    }
    batches = [entry for entry in scoped if entry["event"] == "import_batch_processed"]
    assert {entry["destination"] for entry in batches} == {
        "liked_songs",
        "private_playlist",
    }
    assert any(entry.get("outcome") == "CONFIRMED_AFTER_ATTEMPT" for entry in batches)
    assert all(
        entry["phase"] == "IMPORTING" and entry["items"] > 0 for entry in batches
    )
    return len(batches)


def run():
    seed = secrets.token_hex(18)
    key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    env = {
        **os.environ,
        "SMOKE_SEED": seed,
        "ENCRYPTION_KEY": key,
        "SPOTIFY_CLIENT_ID": "offline-client",
    }
    name = f"musicbridge-smoke-{secrets.token_hex(5)}"
    image = "musicbridge-mvp-acceptance"
    docker("build", "-t", image, ".", capture=False)
    docker("volume", "create", name)
    started = time.monotonic()
    try:
        try:
            docker(
                "run",
                "--detach",
                "--name",
                name,
                "--network",
                "none",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--mount",
                f"type=volume,source={name},target=/data",
                "--mount",
                f"type=bind,source={REPO / 'acceptance'},target=/acceptance,readonly",
                "--env",
                "SMOKE_SEED",
                "--env",
                "ENCRYPTION_KEY",
                "--env",
                "SPOTIFY_CLIENT_ID",
                "--env",
                "PYTHONPATH=/app",
                image,
                "sh",
                "-ec",
                "python -m alembic upgrade head && exec python /acceptance/providers.py",
                env=env,
            )
            state = json.loads(docker("inspect", name))[0]
            assert state["Config"]["User"] == "10001:10001"
            assert state["HostConfig"]["NetworkMode"] == "none"
            assert state["HostConfig"]["Privileged"] is False
            assert not state["HostConfig"]["PortBindings"]
            assert {mount["Destination"] for mount in state["Mounts"]} == {
                "/data",
                "/acceptance",
            }
            values = {}
            for phase in PHASES:
                details = json.loads(
                    docker(
                        "exec",
                        name,
                        "python",
                        "/acceptance/scenario.py",
                        phase,
                        timeout=1020,
                    )
                )
                values[phase] = details
                print(f"{phase}: {json.dumps(details)}", flush=True)
                if phase in ("search", "import"):
                    docker("kill", name)
                    docker("start", name)
            log_text = docker("logs", name, stderr=subprocess.STDOUT)
            batch_events = verify_logs(log_text, seed, key)
            for path in (REPO / "acceptance").glob("*.py"):
                source = path.read_text()
                assert seed not in source and key not in source
            checkout = subprocess.run(
                ("git", "rev-parse", "--is-inside-work-tree"),
                cwd=REPO,
                check=False,
                capture_output=True,
                text=True,
            )
            if checkout.stdout.strip() == "true":
                result = subprocess.run(
                    (
                        "git",
                        "grep",
                        "--quiet",
                        "--fixed-strings",
                        "-e",
                        seed,
                        "-e",
                        key,
                    ),
                    cwd=REPO,
                    check=False,
                )
                assert result.returncode == 1, "Synthetic secret found in tracked files"
            peak = max(row["cgroup_peak_bytes"] for row in values.values())
            assert peak <= LIMIT_BYTES, (
                f"Container peak {peak} exceeds {LIMIT_BYTES} bytes"
            )
            print(
                json.dumps(
                    {
                        "seconds": round(time.monotonic() - started, 1),
                        "cgroup_peak_bytes": peak,
                        "app_rss_peak_bytes": max(
                            row["app_rss_peak_bytes"] for row in values.values()
                        ),
                        "batch_log_events": batch_events,
                    }
                ),
                flush=True,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            result = subprocess.run(
                ("docker", "logs", "--tail", "12", name),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                check=False,
            )
            print(result.stdout.replace(seed, "[redacted]").replace(key, "[redacted]"))
            raise
        finally:
            subprocess.run(
                ("docker", "rm", "-f", name), check=False, stdout=subprocess.DEVNULL
            )
    finally:
        docker("volume", "rm", name)


if __name__ == "__main__":
    run()
