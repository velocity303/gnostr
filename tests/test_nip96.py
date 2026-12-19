"""NIP-96 protocol-layer tests (GNOSTR-FILES t_1c291691).

Transport is monkeypatched (nip96._request) with canned replies whose shape
was captured from LIVE nostrcheck.me probes on 2026-12-18 (see module
docstring in nip96.py + live_e2e below, opt-in). Signing uses the real
nostr_utils keypair — the NIP-98 events must actually sign, not just shape.
"""

import base64
import hashlib
import json

import pytest

from gnostr import nip96, nostr_utils


@pytest.fixture(autouse=True)
def _clean_discover_cache():
    nip96.clear_discover_cache()
    yield
    nip96.clear_discover_cache()


class Recorder:
    """Stand-in for nip96._request: records calls, serves canned replies."""

    def __init__(self, replies):
        # replies: list of (status, body); call i gets replies[i], the LAST
        # reply repeats for any later call (discover stays sticky). A callable
        # reply is invoked with the request kwargs.
        self.replies = list(replies)
        self.calls = []
        self._i = 0

    def __call__(self, url, method="GET", headers=None, data=None, timeout=None):
        self.calls.append(
            {"url": url, "method": method, "headers": dict(headers or {}), "data": data}
        )
        reply = self.replies[min(self._i, len(self.replies) - 1)]
        self._i += 1
        if callable(reply):
            return reply(url=url, method=method, headers=headers, data=data)
        return reply


NIP96_DOC = {
    "api_url": "https://cdn.nostrcheck.me",
    "plans": {"free": {"max_byte_size": 104857600}},
}

UPLOAD_REPLY = {
    "status": 200,
    "message": "File uploaded successfully",
    "nip94_event": {
        "tags": [
            ["url", "https://cdn.nostrcheck.me/aaaa1111.webp"],
            ["ox", "719171db19525d9d08dd69cb716a18158a249b7b3b3ec4bbdec5698dca104b7b"],
            ["m", "image/webp"],
            ["dim", "24x24"],
            ["size", "71718"],
        ]
    },
}

LIST_REPLY = {
    "files": [
        {
            "fileid": 12,
            "created_at": 1710000000,
            "tags": [
                ["url", "https://cdn.nostrcheck.me/aaaa1111.webp"],
                [
                    "ox",
                    "719171db19525d9d08dd69cb716a18158a249b7b3b3ec4bbdec5698dca104b7b",
                ],
                ["m", "image/webp"],
                ["size", "71718"],
            ],
        },
        {  # junk row: no url -> skipped, never a crash
            "fileid": 13,
            "tags": [["ox", "deadbeef"]],
        },
    ]
}


def _signer(event):
    priv, pub = nostr_utils.generate_keypair()
    event = {**event, "pubkey": pub}
    return nostr_utils.sign_event(event, priv)


def _png(tmp_path, name="pfp.png"):
    path = tmp_path / name
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 128)
    return str(path)


# -- NIP-98 auth ---------------------------------------------------------------


def test_auth_event_shape():
    ev = nip96.auth_event("https://cdn.example/x", "POST", payload_b64="abc")
    assert ev["kind"] == 27235
    tags = {t[0]: t[1] for t in ev["tags"]}
    assert tags["u"] == "https://cdn.example/x"
    assert tags["t"] == "POST"
    assert tags["payload"] == "abc"


def test_auth_header_signs_and_encodes():
    signed = json.loads(
        base64.b64decode(
            nip96.auth_header(_signer, "https://s/x", "GET").removeprefix("Nostr ")
        )
    )
    assert signed["kind"] == 27235
    assert signed["id"] and signed["sig"]
    assert signed["pubkey"]  # signing funnel filled it


def test_auth_header_without_key_raises():
    with pytest.raises(nip96.Nip96Error, match="No private key"):
        nip96.auth_header(lambda _ev: None, "https://s/x", "GET")


def test_payload_tag_is_b64_of_sha256_digest_bytes():
    body = b"hello"
    header = nip96.auth_header(_signer, "https://s/x", "POST", body_bytes=body)
    signed = json.loads(base64.b64decode(header.removeprefix("Nostr ")))
    want = base64.b64encode(hashlib.sha256(body).digest()).decode()
    tags = {t[0]: t[1] for t in signed["tags"]}
    assert tags["payload"] == want


# -- discovery -------------------------------------------------------------


def test_discover_uses_wellknown_and_caches(monkeypatch):
    rec = Recorder([(200, json.dumps(NIP96_DOC))])
    monkeypatch.setattr(nip96, "_request", rec)
    doc = nip96.discover("https://nostrcheck.me")
    assert doc["api_url"] == "https://cdn.nostrcheck.me"
    nip96.discover("https://nostrcheck.me")
    assert len(rec.calls) == 1  # cached (TTL)
    assert rec.calls[0]["url"] == "https://nostrcheck.me/.well-known/nostr/nip96.json"


def test_discover_fallback_when_missing(monkeypatch):
    rec = Recorder([(404, "not found")])
    monkeypatch.setattr(nip96, "_request", rec)
    assert nip96.api_url("https://files.example") == "https://files.example"


# -- upload ----------------------------------------------------------------


def test_upload_parses_nip94_and_sends_nip98(monkeypatch, tmp_path):
    rec = Recorder([(200, json.dumps(NIP96_DOC)), (200, json.dumps(UPLOAD_REPLY))])
    monkeypatch.setattr(nip96, "_request", rec)
    path = _png(tmp_path)
    entry = nip96.upload_file("https://nostrcheck.me", path, _signer)
    assert entry["url"] == "https://cdn.nostrcheck.me/aaaa1111.webp"
    assert entry["ox"] == UPLOAD_REPLY["nip94_event"]["tags"][1][1]
    assert entry["mime"] == "image/webp"
    assert entry["dim"] == "24x24"
    assert entry["size"] == 71718
    assert entry["sha256"] == hashlib.sha256(open(path, "rb").read()).hexdigest()

    post = rec.calls[-1]
    assert post["method"] == "POST"
    assert post["url"] == "https://cdn.nostrcheck.me"
    assert post["headers"]["Authorization"].startswith("Nostr ")
    assert post["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")
    assert b'name="file"; filename="pfp.png"' in post["data"]
    # NIP-96 payload tag = sha256 of the FILE (nostrcheck.me enforces this)
    signed = json.loads(base64.b64decode(post["headers"]["Authorization"].removeprefix("Nostr ")))
    tags = {t[0]: t[1] for t in signed["tags"]}
    assert tags["payload"] == base64.b64encode(bytes.fromhex(entry["sha256"])).decode()


def test_upload_rejected_surfaces_server_message(monkeypatch, tmp_path):
    rec = Recorder(
        [
            (200, json.dumps(NIP96_DOC)),
            (501, json.dumps({"message": "file too big for free tier"})),
        ]
    )
    monkeypatch.setattr(nip96, "_request", rec)
    with pytest.raises(nip96.Nip96Error, match="501.*file too big"):
        nip96.upload_file("https://nostrcheck.me", _png(tmp_path), _signer)


def test_upload_local_cap_fires_before_network(monkeypatch, tmp_path):
    rec = Recorder([(200, json.dumps(NIP96_DOC))])
    monkeypatch.setattr(nip96, "_request", rec)
    with pytest.raises(
        nip96.Nip96Error, match="over the 0 MB|over the .* upload limit"
    ):
        nip96.upload_file(
            "https://nostrcheck.me", _png(tmp_path), _signer, max_bytes=10
        )


def test_upload_server_plan_cap_fires_before_network(monkeypatch, tmp_path):
    small_doc = {
        "api_url": "https://cdn.example",
        "plans": {"free": {"max_byte_size": 4096}},
    }
    rec = Recorder([(200, json.dumps(small_doc))])
    monkeypatch.setattr(nip96, "_request", rec)
    big = tmp_path / "big.png"
    big.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 8192)
    with pytest.raises(nip96.Nip96Error, match="server limit"):
        nip96.upload_file("https://example", str(big), _signer)
    assert len(rec.calls) == 1  # only the discover call; upload never sent


def test_upload_202_polls_processing_url(monkeypatch, tmp_path):
    processing = {
        "status": "success",
        "message": "File enqueued for processing",
        "processing_url": "https://cdn.nostrcheck.me/360924",
        "nip94_event": UPLOAD_REPLY["nip94_event"],
    }
    done = {"status": "success", "message": "File processed", "nip94_event": UPLOAD_REPLY["nip94_event"]}
    rec = Recorder([(200, json.dumps(NIP96_DOC)), (202, json.dumps(processing)), (200, json.dumps(done))])
    monkeypatch.setattr(nip96, "_request", rec)
    monkeypatch.setattr(nip96.time, "sleep", lambda _s: None)
    entry = nip96.upload_file("https://nostrcheck.me", _png(tmp_path), _signer)
    assert entry["url"] == "https://cdn.nostrcheck.me/aaaa1111.webp"
    poll = rec.calls[-1]
    assert poll["url"] == "https://cdn.nostrcheck.me/360924"
    assert poll["method"] == "GET"
    assert poll["headers"]["Authorization"].startswith("Nostr ")  # NIP-98 GET


def test_upload_url_missing_raises(monkeypatch, tmp_path):
    broken = {"status": 200, "nip94_event": {"tags": [["ox", "abc"]]}}
    rec = Recorder([(200, json.dumps(NIP96_DOC)), (200, json.dumps(broken))])
    monkeypatch.setattr(nip96, "_request", rec)
    with pytest.raises(nip96.Nip96Error, match="no URL"):
        nip96.upload_file("https://nostrcheck.me", _png(tmp_path), _signer)


# -- list ----------------------------------------------------------------


def test_list_uses_host_override_and_parses(monkeypatch):
    rec = Recorder([(200, json.dumps(NIP96_DOC)), (200, json.dumps(LIST_REPLY))])
    monkeypatch.setattr(nip96, "_request", rec)
    entries = nip96.list_files("https://nostrcheck.me", _signer)
    # nostrcheck.me: api_url serves HTML; the real list endpoint is /api/v2/media
    assert rec.calls[-1]["url"] == "https://nostrcheck.me/api/v2/media?page=0&count=50"
    assert rec.calls[-1]["method"] == "GET"
    assert rec.calls[-1]["headers"]["Authorization"].startswith("Nostr ")
    assert len(entries) == 1  # junk row skipped
    assert entries[0]["url"].endswith(".webp")
    assert entries[0]["created_at"] == 1710000000


def test_list_spec_fallback_to_api_url(monkeypatch):
    small_doc = {"api_url": "https://files.example/api"}
    rec = Recorder([(200, json.dumps(small_doc)), (200, json.dumps({"files": []}))])
    monkeypatch.setattr(nip96, "_request", rec)
    entries = nip96.list_files("https://files.example", _signer)
    assert entries == []
    assert rec.calls[-1]["url"] == "https://files.example/api?page=0&count=50"


def test_list_error_raises_clear_message(monkeypatch):
    rec = Recorder([(200, json.dumps(NIP96_DOC)), (401, "nope")])
    monkeypatch.setattr(nip96, "_request", rec)
    with pytest.raises(nip96.Nip96Error, match="401"):
        nip96.list_files("https://nostrcheck.me", _signer)


# -- delete ----------------------------------------------------------------


def test_delete_url_and_result(monkeypatch):
    rec = Recorder([(200, json.dumps(NIP96_DOC)), (200, "ok")])
    monkeypatch.setattr(nip96, "_request", rec)
    ox = "719171db19525d9d08dd69cb716a18158a249b7b3b3ec4bbdec5698dca104b7b"
    assert nip96.delete_file("https://nostrcheck.me", _signer, ox) is True
    call = rec.calls[-1]
    assert call["method"] == "DELETE"
    assert call["url"] == f"https://cdn.nostrcheck.me/{ox}"
    assert call["headers"]["Authorization"].startswith("Nostr ")


def test_delete_failure_returns_false(monkeypatch):
    rec = Recorder([(200, json.dumps(NIP96_DOC)), (404, "gone")])
    monkeypatch.setattr(nip96, "_request", rec)
    assert nip96.delete_file("https://nostrcheck.me", _signer, "abc") is False


def test_delete_without_id_raises(monkeypatch):
    monkeypatch.setattr(nip96, "_request", Recorder([(200, json.dumps(NIP96_DOC))]))
    with pytest.raises(nip96.Nip96Error, match="no server id"):
        nip96.delete_file("https://nostrcheck.me", _signer, "")


# -- uploader backend wiring -------------------------------------------------


def test_uploader_routes_nip96_backend(monkeypatch, tmp_path):
    from gnostr import nip96 as nip96_mod
    from gnostr import uploader

    path = _png(tmp_path)
    monkeypatch.setattr(
        uploader,
        "settings_get",
        lambda key, default=None: {
            "upload-backend": "nip96",
            "nip96-server-url": "https://nostrcheck.me",
            "upload-max-mb": 20,
        }.get(key, default),
    )
    seen = {}

    def fake_upload(server, p, sign_fn, mime=None, max_bytes=None):
        seen.update(server=server, path=p, mime=mime, max_bytes=max_bytes)
        return {
            "url": "https://x/1",
            "ox": "1",
            "mime": "image/png",
            "size": 1,
            "dim": "",
        }

    monkeypatch.setattr(nip96_mod, "upload_file", fake_upload)
    result = uploader.upload_file(path, sign_fn=_signer)
    assert result["url"] == "https://x/1"
    assert seen["server"] == "https://nostrcheck.me"
    assert seen["max_bytes"] == 20 * 1024 * 1024


def test_uploader_wraps_nip96_error(monkeypatch, tmp_path):
    from gnostr import nip96 as nip96_mod
    from gnostr import uploader

    monkeypatch.setattr(
        uploader,
        "settings_get",
        lambda key, default=None: {"upload-backend": "nip96"}.get(key, default),
    )

    def boom(*a, **k):
        raise nip96_mod.Nip96Error("Upload rejected (501): too big")

    monkeypatch.setattr(nip96_mod, "upload_file", boom)
    with pytest.raises(uploader.UploadError, match="501"):
        uploader.upload_file(_png(tmp_path), sign_fn=_signer)


def test_human_size():
    assert nip96.human_size(512) == "512 B"
    assert nip96.human_size(2048) == "2.0 KB"
    assert nip96.human_size(None) == ""
