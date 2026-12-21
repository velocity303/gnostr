"""Tests for tools/mirror-release.sh (release-pipeline-v1 §8 R2, §9 V4).

The real bash script runs against an in-process stub of the Gitea + GitHub
release APIs and a local bare git repo standing in for the GitHub mirror.
No network, no real GitHub. Covers: the ALLOW_GITHUB_PUSH human gate, dry-run
read-only mode, full mirror parity (identical asset sets, non-empty notes on
both sides), prerelease propagation, and update-in-place of an existing
drifted GitHub release.
"""

import http.server
import json
import os
import socketserver
import subprocess
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "tools" / "mirror-release.sh"
TAG = "v9.9.9"


class State:
    def __init__(self):
        self.gitea_release = None
        self.gitea_assets = {}  # id -> bytes
        self.gh_release = None  # dict: id, tag_name, name, body, prerelease
        self.gh_assets = {}  # id -> {"name": str, "bytes": bytes}
        self.next_id = 100
        self.writes = []  # (method, path) for every POST/PATCH/DELETE


class Stub(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # silence per-request stderr noise
        pass

    @property
    def st(self):
        return self.server.state

    def _json(self, code, obj):
        self._raw(code, json.dumps(obj).encode(), "application/json")

    def _raw(self, code, body, ctype="application/octet-stream"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n)

    # --- routing -------------------------------------------------------------
    def do_GET(self):
        path = urlparse(self.path).path
        parts = path.split("/")
        st = self.st
        # Gitea: /api/v1/repos/{o}/{r}/releases/tags/{tag} | releases/assets/{id}
        if (
            path.startswith("/api/v1/repos/")
            and len(parts) == 9
            and parts[6] == "releases"
        ):
            if (
                parts[7] == "tags"
                and st.gitea_release
                and parts[8] == st.gitea_release["tag_name"]
            ):
                self._json(200, st.gitea_release)
            elif parts[7] == "assets" and int(parts[8]) in st.gitea_assets:
                self._raw(200, st.gitea_assets[int(parts[8])])
            else:
                self._json(404, {"message": "Not Found"})
        # GitHub: /gh/repos/{o}/{r}/releases/tags/{tag}
        elif path.startswith("/gh/repos/") and len(parts) == 8 and parts[6] == "tags":
            if st.gh_release and parts[7] == st.gh_release["tag_name"]:
                self._json(200, st.gh_release)
            else:
                self._json(404, {"message": "Not Found"})
        # GitHub: /gh/repos/{o}/{r}/releases/{id}/assets
        elif path.startswith("/gh/repos/") and len(parts) == 8 and parts[7] == "assets":
            mine = [
                {"id": i, "name": a["name"]}
                for i, a in st.gh_assets.items()
                if st.gh_release and i in st.gh_release["asset_ids"]
            ]
            self._json(200, mine)
        else:
            self._json(404, {"message": "Not Found"})

    def do_POST(self):
        path = urlparse(self.path)
        parts = path.path.split("/")
        st = self.st
        st.writes.append(("POST", self.path))
        # GitHub create release: /gh/repos/{o}/{r}/releases
        if path.path.startswith("/gh/repos/") and len(parts) == 6:
            data = json.loads(self._body())
            rid = st.next_id
            st.next_id += 1
            st.gh_release = {
                "id": rid,
                "tag_name": data["tag_name"],
                "name": data["name"],
                "body": data["body"],
                "prerelease": data["prerelease"],
                "asset_ids": [],
            }
            self._json(201, st.gh_release)
            return
        # GitHub upload asset: /gh/repos/{o}/{r}/releases/{id}/assets?name=X
        if (
            path.path.startswith("/gh/repos/")
            and len(parts) == 8
            and parts[7] == "assets"
        ):
            name = parse_qs(path.query).get("name", ["?"])[0]
            blob = self._body()
            aid = st.next_id
            st.next_id += 1
            st.gh_assets[aid] = {"name": name, "bytes": blob}
            if st.gh_release:
                st.gh_release["asset_ids"].append(aid)
            self._json(201, {"id": aid, "name": name})
            return
        self._json(404, {"message": "Not Found"})

    def do_PATCH(self):
        path = urlparse(self.path)
        parts = path.path.split("/")
        st = self.st
        st.writes.append(("PATCH", self.path))
        if path.path.startswith("/gh/repos/") and len(parts) == 7 and st.gh_release:
            data = json.loads(self._body())
            st.gh_release.update({k: v for k, v in data.items() if k != "tag_name"})
            self._json(200, st.gh_release)
            return
        self._json(404, {"message": "Not Found"})

    def do_DELETE(self):
        path = urlparse(self.path)
        parts = path.path.split("/")
        st = self.st
        st.writes.append(("DELETE", self.path))
        # GitHub delete asset: /gh/repos/{o}/{r}/releases/assets/{id}
        if (
            path.path.startswith("/gh/repos/")
            and len(parts) == 8
            and parts[6] == "assets"
        ):
            aid = int(parts[7])
            st.gh_assets.pop(aid, None)
            if st.gh_release and aid in st.gh_release["asset_ids"]:
                st.gh_release["asset_ids"].remove(aid)
            self._json(204, {})
            return
        self._json(404, {"message": "Not Found"})


@pytest.fixture()
def stub():
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Stub)
    server.daemon_threads = True
    server.state = State()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def seed_gitea(
    st,
    body="## Changes\n\n- feat: mirror me",
    prerelease=False,
    assets=("gnostr-9.9.9-amd64.flatpak", "gnostr-9.9.9-amd64.flatpak.sha256"),
):
    asset_list = []
    for name in assets:
        aid = st.next_id
        st.next_id += 1
        st.gitea_assets[aid] = f"content-of:{name}".encode()
        asset_list.append({"id": aid, "name": name})
    st.gitea_release = {
        "tag_name": TAG,
        "name": TAG,
        "body": body,
        "prerelease": prerelease,
        "assets": asset_list,
    }


@pytest.fixture()
def git_env(tmp_path):
    """Throwaway source repo carrying TAG + a bare repo standing in for the mirror."""

    def git(*args, cwd):
        subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            check=True,
            capture_output=True,
            env={
                **os.environ,
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_SYSTEM": "/dev/null",
            },
        )

    src = tmp_path / "src"
    src.mkdir()
    git("init", "-q", cwd=src)
    git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "init",
        cwd=src,
    )
    git("tag", TAG, cwd=src)
    mirror = tmp_path / "mirror.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", str(mirror)], check=True, capture_output=True
    )
    return {"src": src, "mirror": mirror}


def run_script(git_env, stub, extra_env=None, tag=TAG):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(git_env["src"]),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GITEA_URL": f"http://127.0.0.1:{stub.server_address[1]}",
        "GITEA_REPO": "VelocityNet/gnostr",
        "GITHUB_API": f"http://127.0.0.1:{stub.server_address[1]}/gh",
        "GITHUB_REPO": "velocity303/gnostr",
        "GITHUB_TOKEN": "ghp_test",
        "GITHUB_GIT_URL": str(git_env["mirror"]),
    }
    env.update(extra_env or {})
    return subprocess.run(
        [str(SCRIPT), tag],
        cwd=str(git_env["src"]),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def mirror_has_tag(git_env, tag=TAG):
    res = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
        cwd=str(git_env["mirror"]),
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


def src_tag_sha(git_env, tag=TAG):
    res = subprocess.run(
        ["git", "rev-parse", f"refs/tags/{tag}"],
        cwd=str(git_env["src"]),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def test_requires_tag_arg(git_env, stub):
    res = subprocess.run([str(SCRIPT)], capture_output=True, text=True)
    assert res.returncode == 64
    assert "usage" in res.stderr


def test_refuses_without_gate(git_env, stub):
    """Human gate (spec §7): no ALLOW_GITHUB_PUSH -> refuse before any write."""
    seed_gitea(stub.state)
    res = run_script(git_env, stub)
    assert res.returncode == 2
    assert "ALLOW_GITHUB_PUSH" in res.stderr
    assert stub.state.writes == []
    assert not mirror_has_tag(git_env)


def test_dry_run_writes_nothing(git_env, stub):
    seed_gitea(stub.state)
    res = run_script(git_env, stub, {"DRY_RUN": "1"})
    assert res.returncode == 0, res.stderr
    assert "DRY-RUN" in res.stdout
    assert stub.state.writes == []
    assert not mirror_has_tag(git_env)


def test_full_mirror_parity_v4(git_env, stub):
    """§9 V4: after sync, asset name sets identical, notes non-empty on both."""
    st = stub.state
    seed_gitea(st)
    res = run_script(git_env, stub, {"ALLOW_GITHUB_PUSH": "1"})
    assert res.returncode == 0, res.stderr + res.stdout
    assert "PARITY OK" in res.stdout
    gh = st.gh_release
    gitea = st.gitea_release
    gitea_names = {a["name"] for a in gitea["assets"]}
    gh_names = {st.gh_assets[i]["name"] for i in gh["asset_ids"]}
    assert gitea_names == gh_names  # V4: identical sets
    assert (gh["body"] or "").strip()  # V4: notes non-empty on both
    assert gh["name"] == gitea["name"]
    assert gh["prerelease"] == gitea["prerelease"]
    # uploaded bytes match the Gitea originals
    for i in gh["asset_ids"]:
        a = st.gh_assets[i]
        assert (
            a["bytes"]
            == st.gitea_assets[
                next(x["id"] for x in gitea["assets"] if x["name"] == a["name"])
            ]
        )
    # tag reached the mirror
    assert mirror_has_tag(git_env)


def test_prerelease_flag_propagates(git_env, stub):
    st = stub.state
    seed_gitea(st, prerelease=True)
    res = run_script(git_env, stub, {"ALLOW_GITHUB_PUSH": "1"})
    assert res.returncode == 0, res.stderr + res.stdout
    assert st.gh_release["prerelease"] is True


def test_empty_notes_refused(git_env, stub):
    seed_gitea(stub.state, body="   ")
    res = run_script(git_env, stub, {"ALLOW_GITHUB_PUSH": "1"})
    assert res.returncode != 0
    assert "notes" in res.stderr.lower()
    assert stub.state.writes == []


def test_missing_gitea_release_fails(git_env, stub):
    res = run_script(git_env, stub, {"ALLOW_GITHUB_PUSH": "1"})
    assert res.returncode != 0
    assert stub.state.writes == []


def test_update_existing_drifted_release(git_env, stub):
    """GitHub release exists with wrong name/notes and a stale extra asset."""
    st = stub.state
    seed_gitea(st, body="## Real notes")
    # pre-seed a drifted GitHub release
    st.gh_release = {
        "id": 55,
        "tag_name": TAG,
        "name": "stale name",
        "body": "",
        "prerelease": True,
        "asset_ids": [60],
    }
    st.gh_assets[60] = {"name": "stale-leftover.bin", "bytes": b"old"}
    res = run_script(git_env, stub, {"ALLOW_GITHUB_PUSH": "1"})
    assert res.returncode == 0, res.stderr + res.stdout
    gh = st.gh_release
    assert gh["id"] == 55  # updated in place, not duplicated
    assert gh["name"] == TAG
    assert gh["body"] == "## Real notes"
    assert gh["prerelease"] is False
    names = {st.gh_assets[i]["name"] for i in gh["asset_ids"]}
    assert names == {a["name"] for a in st.gitea_release["assets"]}
    assert "stale-leftover.bin" not in names
