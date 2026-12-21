"""Drive the deployed FastAPI app over loopback inside the offline container."""

import csv
import io
import json
import os
import sqlite3
import sys
import time
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    Request,
    build_opener,
)

from cryptography.fernet import Fernet
from providers import FEATURED, LIKES, PLAYLISTS, ROOT, SEED, TRACK_COUNT, secret, uri


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


BROWSER = build_opener(HTTPCookieProcessor(CookieJar()), NoRedirect())
BASE = "http://127.0.0.1:8080"
MIGRATION = "/api/migrations/1"


def request(path, *, method="GET", body=None, status=200):
    data = json.dumps(body).encode() if body is not None else None
    req = Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        response = BROWSER.open(req, timeout=30)
    except HTTPError as error:
        response = error
    with response:
        payload = response.read()
        for secret_value in (SEED, os.environ["ENCRYPTION_KEY"]):
            assert secret_value.encode() not in payload
            assert all(secret_value not in value for value in response.headers.values())
        if response.status != status:
            raise AssertionError(
                f"{method} {urlsplit(path).path}: {response.status}, expected {status}"
            )
        return payload, response.headers


def api(path, **kwargs):
    payload, _ = request(path, **kwargs)
    return json.loads(payload) if payload else None


def wait(check, label, timeout=900):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if result := check():
            return result
        time.sleep(0.2)
    raise AssertionError(f"Timeout waiting for {label}")


def ready():
    try:
        return api("/health") == {"status": "ok"}
    except (OSError, URLError):
        return False


def status(path, expected):
    def check():
        progress = api(f"{path}/progress")
        if progress["status"] == expected:
            return progress
        assert progress["status"] != "FAILED", progress
        return None

    return wait(check, expected)


def events():
    path = ROOT / "mock-events.jsonl"
    return (
        [json.loads(row) for row in path.read_text().splitlines()]
        if path.exists()
        else []
    )


def library():
    return json.loads((ROOT / "mock-library.json").read_text())


def memory():
    peak = int(Path("/sys/fs/cgroup/memory.peak").read_text(encoding="ascii"))
    with open("/proc/1/status", encoding="ascii") as info:
        hwm = next(line for line in info if line.startswith("VmHWM:"))
    return {"cgroup_peak_bytes": peak, "app_rss_peak_bytes": int(hwm.split()[1]) * 1024}


def connect():
    home, headers = request("/")
    assert b'<div id="root"></div>' in home and "text/html" in headers["Content-Type"]
    yandex = api(
        "/api/connections/yandex", method="POST", body={"token": secret("yandex")}
    )
    assert yandex["id"] == 1
    _, headers = request("/api/auth/spotify?return_to=app", status=302)
    authorization = parse_qs(urlsplit(headers["Location"]).query)
    assert authorization["code_challenge_method"] == ["S256"]
    bad = urlencode({"state": "not-the-oauth-state", "code": secret("oauth-code")})
    request(f"/api/auth/spotify/callback?{bad}", status=400)
    good = urlencode({"state": authorization["state"][0], "code": secret("oauth-code")})
    _, returned = request(f"/api/auth/spotify/callback?{good}", status=303)
    assert returned["Location"] == "/?spotify=connected"
    request(f"/api/auth/spotify/callback?{good}", status=400)
    assert [row["provider"] for row in api("/api/connections")] == ["yandex", "spotify"]
    collections = api("/api/connections/1/collections")
    assert [row["id"] for row in collections] == ["liked_tracks", *PLAYLISTS]


def create(*ids, likes=False):
    return api(
        "/api/migrations",
        method="POST",
        status=201,
        body={
            "source_connection_id": 1,
            "target_connection_id": 2,
            "playlist_ids": ids,
            "include_likes": likes,
            "copy_likes_to_playlist": likes,
        },
    )


def confirm(path):
    preview = api(f"{path}/preview")
    assert preview["can_confirm"] is True
    payload = {"preview_token": preview["preview_token"]}
    api(f"{path}/import", method="POST", body=payload)
    return preview, payload


def reach_search_checkpoint():
    connect()
    assert create("7", "8", likes=True)["id"] == 1
    api(f"{MIGRATION}/start", method="POST", status=202)
    progress = status(MIGRATION, "WAITING_RATE_LIMIT")
    assert progress["error"] == "spotify_rate_limited" and progress["resume_at"]
    _, headers = request(f"{MIGRATION}/resume", method="POST", status=409)
    assert 1 <= int(headers["Retry-After"]) <= 6
    progress = status(MIGRATION, "WAITING_QUOTA")
    assert (
        progress["error"] == "spotify_quota_exceeded" and progress["resume_at"] is None
    )
    api(f"{MIGRATION}/resume", method="POST", status=202)
    wait((ROOT / "search-checkpoint").exists, "in-flight search")
    progress = api(f"{MIGRATION}/progress")
    assert (progress["total"], progress["processed"]) == (TRACK_COUNT, 100)
    assert not any(
        row[0] in {"save_likes", "create_playlist", "append"} for row in events()
    )
    return {"checkpoint_matches": progress["processed"]}


def reach_import_checkpoint():
    progress = status(MIGRATION, "PAUSED")
    assert (progress["phase"], progress["processed"]) == ("MATCHING", 100)
    api(f"{MIGRATION}/resume", method="POST", status=202)
    checked = status(MIGRATION, "AWAITING_REVIEW")
    assert checked["counts"] == {"MATCHED": TRACK_COUNT - 1, "REVIEW_REQUIRED": 1}
    search_ids = [row[1] for row in events() if row[0] == "search"]
    assert sorted(search_ids) == list(range(1, TRACK_COUNT + 1))
    assert sum(row[0] == "refresh" for row in events()) == 1
    assert sum(row[0] == "temporary_503" for row in events()) == 1
    batch_sizes = [row[1] for row in events() if row[0] == "yandex_batch"]
    assert sum(batch_sizes) == TRACK_COUNT and max(batch_sizes) == 50

    attention = api(f"{MIGRATION}/tracks")["items"]
    assert len(attention) == 1 and attention[0]["track"]["source_id"] == str(FEATURED)
    assert not api(f"{MIGRATION}/preview")["can_confirm"]
    match_id = attention[0]["match"]["id"]
    decision = api(
        f"/api/matches/{match_id}",
        method="PATCH",
        body={
            "action": "select",
            "spotify_track": uri(FEATURED),
        },
    )
    assert decision["status"] == "MATCHED" and decision["manually_selected"]
    assert not any(
        row[0] in {"save_likes", "create_playlist", "append"} for row in events()
    )
    api(
        f"{MIGRATION}/import",
        method="POST",
        body={"preview_token": "0" * 64},
        status=409,
    )
    assert not any(
        row[0] in {"save_likes", "create_playlist", "append"} for row in events()
    )
    preview, payload = confirm(MIGRATION)
    (ROOT / "receipt.json").write_text(json.dumps(payload))
    assert preview["total_positions"] == len(LIKES) + sum(
        len(PLAYLISTS[k][1]) for k in ("7", "8")
    )
    wait((ROOT / "import-checkpoint").exists, "in-flight Spotify playlist append")
    assert len([row for row in events() if row[0] == "append"]) == 1
    return {
        "automatic": TRACK_COUNT - 1,
        "manual": 1,
        "source_positions": preview["total_positions"],
    }


def finish_import():
    progress = status(MIGRATION, "PAUSED")
    assert progress["phase"] == "IMPORTING"
    api(f"{MIGRATION}/resume", method="POST", status=202)
    status(MIGRATION, "COMPLETED")
    state = library()
    remote = state["playlists"]
    assert len(remote) == 3 and sorted(state["liked"]) == sorted(
        {uri(n) for n in LIKES}
    )
    remaining = {row["name"]: row for row in remote.values()}
    for key in ("7", "8"):
        name, ordered = PLAYLISTS[key]
        row = remaining.pop(name)
        assert row["items"] == [uri(n) for n in ordered]
        assert (
            row["public"] is False and row["description"] == "Mock source description"
        )
    (copy,) = remaining.values()
    assert copy["items"] == [uri(n) for n in LIKES] and copy["public"] is False
    saved_events = events()
    assert sum(row[0] == "create_playlist" for row in saved_events) == 3
    appends = [row for row in saved_events if row[0] == "append"]
    assert len({tuple(row[1:3]) for row in appends}) == len(appends)
    writes = len(saved_events)
    payload = json.loads((ROOT / "receipt.json").read_text())
    assert (
        api(f"{MIGRATION}/import", method="POST", body=payload)["status"] == "COMPLETED"
    )
    assert len(events()) == writes
    report = api(f"{MIGRATION}/report?limit=1")
    assert report["unique_source_tracks"] == TRACK_COUNT
    assert (
        report["source_positions"] == 12_003
        and report["destination_positions"] == 14_004
    )
    counts = {
        "added": 14_001,
        "already_present": 2,
        "skipped": 1,
        "not_found": 0,
        "errors": 0,
        "pending": 0,
    }
    assert report["counts"] == counts
    payload = api(f"{MIGRATION}/report/export?format=json")
    assert payload["counts"] == counts and "positions" not in payload
    csv_data, headers = request(f"{MIGRATION}/report/export?format=csv")
    assert "migration-1.csv" in headers["Content-Disposition"]
    scope = next(csv.DictReader(io.StringIO(csv_data.decode())))
    assert all(int(scope[key]) == count for key, count in counts.items())
    with sqlite3.connect(ROOT / "musicbridge.db") as db:
        encrypted = db.execute(
            "SELECT encrypted_credentials FROM connections"
        ).fetchall()
        fernet = Fernet(os.environ["ENCRYPTION_KEY"])
        assert len(encrypted) == 2 and all(
            SEED.encode() not in row[0] for row in encrypted
        )
        assert all(SEED.encode() in fernet.decrypt(row[0]) for row in encrypted)
    return {
        "counts": counts,
        "playlist_pages": sum(row[0] == "playlist_page" for row in saved_events),
        "spotify_requests": sum(row[0] == "spotify_request" for row in saved_events),
        "search_requests": sum(
            row == ["spotify_request", "GET", "/v1/search"] for row in saved_events
        ),
        "playlist_appends": sum(row[0] == "append" for row in saved_events),
        "liked_batches": sum(row[0] == "save_likes" for row in saved_events),
    }


def cancel_after_batch():
    migration_id = create("9")["id"]
    path = f"/api/migrations/{migration_id}"
    api(f"{path}/start", method="POST", status=202)
    status(path, "AWAITING_REVIEW")
    confirm(path)
    wait((ROOT / "cancel-checkpoint").exists, "first batch of the cancellation case")
    api(f"{path}/cancel", method="POST")
    (ROOT / "cancel-checkpoint-release").touch()
    target = next(
        item for item in api(path)["collections"] if item["source_collection_id"] == "9"
    )

    def saved():
        journal = api(f"{path}/import/items?playlist_id={target['id']}")
        return journal["counts"].get("SAVED") == 100

    wait(saved, "acknowledged first batch")
    assert api(f"{path}/report")["status"] == "CANCELLED"
    state = library()
    playlist_id = target["target_playlist_id"]
    assert state["playlists"][playlist_id]["items"] == [
        uri(n) for n in PLAYLISTS["9"][1][:100]
    ]
    assert [row[2:] for row in events() if row[:2] == ["append", playlist_id]] == [
        [0, 100]
    ]
    request("/api/data", method="DELETE", status=204)
    assert api("/api/migrations")["total"] == 0 and api("/api/connections") == []
    assert state == library()
    return {"cancelled_playlist_positions": 100}


if __name__ == "__main__":
    wait(ready, "application startup", timeout=30)
    steps = {
        "search": reach_search_checkpoint,
        "import": reach_import_checkpoint,
        "report": finish_import,
        "cancel": cancel_after_batch,
    }
    print(json.dumps({**steps[sys.argv[1]](), **memory()}))
