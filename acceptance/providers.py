"""Offline responses at the requests/httpx boundary, mounted only for acceptance."""

import json
import os
import runpy
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import requests
from app.providers.spotify import SCOPES

ROOT = Path("/data")
TRACK_COUNT = 10_000
LIKES = [*range(1, 2001), 1]
PLAYLISTS = {
    "7": ("Mock full playlist", [*range(1, 101), 100, *range(101, 6001)]),
    "8": ("Mock second playlist", [*range(6001, 10_001), 10_000]),
    "9": ("Mock cancel playlist", list(range(201, 406))),
}
FEATURED = TRACK_COUNT
SEED = os.environ.get("SMOKE_SEED", "")


def secret(kind: str) -> str:
    return f"{SEED}-{kind}"


def uri(n: int) -> str:
    return f"spotify:track:T{n:021d}"


def title(n: int) -> str:
    return f"Mock recording {n:05d}"


def isrc(n: int) -> str:
    return f"ZZTST26{n:05d}"


def log(kind: str, *fields: object) -> None:
    with (ROOT / "mock-events.jsonl").open("a") as out:
        print(json.dumps([kind, *fields]), file=out)


def first(name: str) -> bool:
    marker = ROOT / name
    if marker.exists():
        return False
    marker.touch()
    return True


def hold(name: str) -> None:
    (ROOT / name).touch()
    deadline = time.monotonic() + 120
    while not (ROOT / f"{name}-release").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (ROOT / f"{name}-release").exists(), "Mock checkpoint timed out"


def yandex_request(method: str, address: str, **kwargs: object) -> requests.Response:
    url = urlsplit(address)
    assert url.netloc == "api.music.yandex.net"
    assert kwargs["headers"]["Authorization"] == f"OAuth {secret('yandex')}"
    path = url.path
    if method == "GET" and path == "/account/status":
        result = {"account": {"uid": 99, "displayName": "Mock Yandex"}}
    elif method == "GET" and path == "/users/99/playlists/list":
        result = [
            {"kind": int(key), "title": name, "trackCount": len(positions)}
            for key, (name, positions) in PLAYLISTS.items()
        ]
    elif method == "GET" and path == "/users/99/likes/tracks":
        result = {"library": {"tracks": [{"id": n} for n in LIKES]}}
    elif method == "GET" and path.startswith("/users/99/playlists/"):
        name, positions = PLAYLISTS[path.rsplit("/", 1)[1]]
        result = {
            "title": name,
            "description": "Mock source description",
            "trackCount": len(positions),
            "tracks": [{"id": n} for n in positions],
        }
    elif method == "POST" and path == "/tracks":
        data = kwargs["data"]
        # The SDK sends repeated IDs in a form-encoded string.
        form = parse_qs(data) if isinstance(data, str) else data
        ids = form["track-ids"]
        if isinstance(ids, str):
            ids = [ids]
        ids = [int(value) for item in ids for value in str(item).split(",")]
        assert 1 <= len(ids) <= 50
        log("yandex_batch", len(ids))
        result = [
            {
                "id": n,
                "title": title(n),
                "artists": [{"id": 1, "name": "Mock Artist"}],
                "durationMs": 180_000,
                "available": True,
                "isrc": isrc(n),
                "albums": [{"id": 1, "title": "Mock Album"}],
            }
            for n in ids
        ]
    else:
        raise AssertionError(f"Unexpected offline Yandex request {method} {path}")
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps({"result": result}).encode()
    return response


def track(n: int) -> dict:
    return {
        "id": uri(n).split(":")[-1],
        "uri": uri(n),
        "name": title(n) + (" (Live)" if n == FEATURED else ""),
        "artists": [{"name": "Mock Artist"}],
        "album": {"name": "Mock Album"},
        "duration_ms": 180_000,
        "is_playable": True,
        "external_ids": {"isrc": isrc(n)},
    }


class Spotify:
    def __init__(self) -> None:
        self.path = ROOT / "mock-library.json"
        if self.path.is_file():
            self.state = json.loads(self.path.read_text())
        else:
            self.state = {"liked": [uri(1), uri(2)], "playlists": {}}

    def persist(self) -> None:
        pending = self.path.with_suffix(".tmp")
        pending.write_text(json.dumps(self.state))
        pending.replace(self.path)

    def send(self, request: httpx.Request) -> httpx.Response:
        method, path, host = request.method, request.url.path, request.url.host
        params = request.url.params
        playlists = self.state["playlists"]
        if host == "accounts.spotify.com" and path == "/api/token" and method == "POST":
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["refresh_token"]:
                assert form["refresh_token"] == [secret("refresh")]
                log("refresh")
                access = secret("fresh-access")
            else:
                assert form["code"] == [secret("oauth-code")] and form["code_verifier"]
                access = secret("access")
            return httpx.Response(
                200,
                json={
                    "access_token": access,
                    "refresh_token": secret("refresh"),
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": " ".join(SCOPES),
                },
            )
        assert host == "api.spotify.com"
        log("spotify_request", method, path)
        auth = request.headers["Authorization"]
        assert auth in {
            f"Bearer {secret('access')}",
            f"Bearer {secret('fresh-access')}",
        }
        if method == "GET" and path == "/v1/me":
            return httpx.Response(
                200, json={"account_id": "mock-account", "id": "mock-owner"}
            )
        if method == "GET" and path == "/v1/search":
            query = params["q"]
            if not query.startswith("isrc:"):
                return httpx.Response(200, json={"tracks": {"items": [], "next": None}})
            n = int(query[-5:])
            if auth == f"Bearer {secret('access')}":
                return httpx.Response(401)
            if n == 2 and first("transient-503"):
                log("temporary_503")
                return httpx.Response(503)
            if n == 3 and first("rate-limit"):
                return httpx.Response(429, headers={"Retry-After": "6"})
            if n == 4 and first("quota-exceeded"):
                return httpx.Response(429, json={"error": {"reason": "QUOTA_EXCEEDED"}})
            if n == 101 and first("search-interrupted"):
                hold("search-checkpoint")
            log("search", n)
            return httpx.Response(
                200, json={"tracks": {"items": [track(n)], "next": None}}
            )
        if method == "GET" and path.startswith("/v1/tracks/T"):
            return httpx.Response(200, json=track(int(path.rsplit("T", 1)[1])))
        if path in {"/v1/me/library/contains", "/v1/me/library"}:
            uris = params["uris"].split(",")
            assert 1 <= len(uris) <= 40
            liked = set(self.state["liked"])
            if method == "GET" and path.endswith("/contains"):
                return httpx.Response(200, json=[item in liked for item in uris])
            assert method == "PUT" and not liked.intersection(uris)
            self.state["liked"].extend(uris)
            self.persist()
            log("save_likes", len(uris))
            return httpx.Response(200)
        if method == "POST" and path == "/v1/me/playlists":
            body = json.loads(request.content)
            assert body["public"] is False
            target_id = f"P{len(playlists) + 1:021d}"
            playlists[target_id] = {
                "name": body["name"],
                "description": body.get("description"),
                "public": False,
                "items": [],
                "version": 0,
            }
            self.persist()
            log("create_playlist", target_id)
            return httpx.Response(201, json={"id": target_id, "public": False})

        parts = path.split("/")
        assert parts[1:3] == ["v1", "playlists"]
        target_id = parts[3]
        playlist = playlists[target_id]
        items = playlist["items"]
        if method == "GET" and len(parts) == 4:
            return httpx.Response(200, json={"snapshot_id": str(playlist["version"])})
        assert parts[4:] == ["items"]
        if method == "GET":
            start, limit = int(params["offset"]), int(params["limit"])
            assert limit == 50
            log("playlist_page", target_id, start)
            return httpx.Response(
                200,
                json={
                    "offset": start,
                    "total": len(items),
                    "next": "https://api.spotify.com/mock/next"
                    if start + limit < len(items)
                    else None,
                    "items": [
                        {"item": {"uri": item}} for item in items[start : start + limit]
                    ],
                },
            )
        assert method == "POST"
        body = json.loads(request.content)
        assert body["position"] == len(items) and 1 <= len(body["uris"]) <= 100
        items.extend(body["uris"])
        playlist["version"] += 1
        self.persist()
        log("append", target_id, body["position"], len(body["uris"]))
        if first("import-interrupted"):
            hold("import-checkpoint")
        if playlist["name"] == PLAYLISTS["9"][0] and first("cancel-first-batch"):
            hold("cancel-checkpoint")
        return httpx.Response(201, json={"snapshot_id": str(playlist["version"])})


if __name__ == "__main__":
    assert SEED and Path("/sys/class/net/eth0").exists() is False, (
        "Use an isolated container"
    )
    spotify = Spotify()
    transport = httpx.MockTransport(spotify.send)

    def send(_client, request, **_kwargs):
        return transport.handle_request(request)

    requests.request = yandex_request
    httpx.Client.send = send
    runpy.run_module("app", run_name="__main__")
