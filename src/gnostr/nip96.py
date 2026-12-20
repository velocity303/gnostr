"""NIP-96 file storage client — upload / list / delete (GTK-free).

GNOSTR-FILES (t_1c291691): the "My Files" backbone. Upload a local file to
an HTTP file server, get back a NIP-94 signed URL, list the account's
files, delete them — so a new account can go from "no avatar" to a hosted
picture in one flow.

First target server: https://nostrcheck.me (operated, free). Blossom
(NIP-71) can become a second backend later — every call here goes through
the small (discover → NIP-98 auth → HTTP) shape so a BlossomStore with the
same three verbs can sit beside this without touching the UI.

Live probe facts (nostrcheck.me, 2026-12-18, byte-verified):
  * nip96.json: api_url = https://cdn.nostrcheck.me; plans.free
    max_byte_size = 104857600; supported_nips includes 94/96/98.
  * Upload: POST api_url multipart form field "file" + NIP-98 Authorization
    → 200 {"status":200,"nip94_event":{...}}, or 202 "enqueued for
    processing" + processing_url when the server re-encodes (PNG → WebP);
    the 202 body already carries the FINAL url + ox (original sha256 hex),
    and processing_url is polled with NIP-98 GET (401 without auth).
  * List: spec says GET $api_url?page=x&count=y, but cdn.nostrcheck.me
    serves HTML there. nostrcheck.me's real list endpoint is
    GET https://nostrcheck.me/api/v2/media?page=x&count=y (401 without
    NIP-98). Resolved via _LIST_OVERRIDES keyed on server host; spec
    fallback remains api_url for conformant servers.
  * Delete: DELETE $api_url/<ox> with NIP-98 → 200; the download URL then
    404s.
  * NIP-98 Authorization = "Nostr " + base64(compact-JSON kind-27235
    signed event) with tags u=<endpoint>, t=<METHOD>. For NIP-96 uploads
    the payload tag is base64 of the RAW sha256 digest bytes of the FILE
    (NIP-96 §"payload"; nostrcheck.me rejects the body-hash variant with
    "Auth header payload hash mismatch" — live-verified 2026-12-18).

Auth is the account key through the client's signing funnel (sign_fn =
client._sign → libsecret / backend signer); this module never touches keys
itself.
"""

import base64
import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_SERVER = "https://nostrcheck.me"
UPLOAD_FIELD = "file"  # live-verified on nostrcheck.me (NIP-96 example uses "content")
_TIMEOUT = 30
_MAX_REDIRECTS = 5
_LIST_OVERRIDES = {
    # host -> list endpoint (nostrcheck.me: api_url serves HTML, spec path 401s)
    "nostrcheck.me": "https://nostrcheck.me/api/v2/media",
}
_DISCOVER_CACHE = {}  # server -> (monotonic_time, doc)
_DISCOVER_TTL = 300  # nip96.json is static; re-check every 5 min
_UA = "gnostr/1.0 (https://github.com/livingonlinux)"


class Nip96Error(Exception):
    """A NIP-96 server refused us (or refused us in a way the UI must show)."""


# -- discovery ---------------------------------------------------------------


def discover(server, now=None):
    """GET {server}/.well-known/nostr/nip96.json (cached, TTL 300s).

    A server without the well-known doc falls back to treating `server`
    itself as the api_url (upload may still work; list/delete will fail
    with a clear message instead of a crash).
    """
    server = (server or DEFAULT_SERVER).rstrip("/")
    hit = _DISCOVER_CACHE.get(server)
    now = time.monotonic() if now is None else now
    if hit and now - hit[0] < _DISCOVER_TTL:
        return hit[1]
    url = server + "/.well-known/nostr/nip96.json"
    status, body = _request(url)
    doc = {}
    if status == 200:
        try:
            doc = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            doc = {}
    if not isinstance(doc, dict) or not doc.get("api_url"):
        doc = {"api_url": server, "_fallback": True}
    _DISCOVER_CACHE[server] = (now, doc)
    return doc


def clear_discover_cache():
    _DISCOVER_CACHE.clear()


def api_url(server):
    return discover(server).get("api_url") or (server or DEFAULT_SERVER).rstrip("/")


def list_endpoint(server):
    discover(server)  # warm the cache / tolerate missing well-known
    host = urllib.parse.urlparse((server or DEFAULT_SERVER).rstrip("/")).netloc
    if host in _LIST_OVERRIDES:
        return _LIST_OVERRIDES[host]
    return api_url(server)


def max_upload_bytes(server):
    """Free-tier size cap advertised by the server (None when unknown)."""
    plans = discover(server).get("plans") or {}
    free = plans.get("free") or {}
    cap = free.get("max_byte_size")
    return cap if isinstance(cap, int) and cap > 0 else None


# -- NIP-98 auth --------------------------------------------------------------


def auth_event(url, method, payload_b64=None, pub="", created_at=None):
    """Unsigned kind-27235 event (NIP-98). payload_b64 = base64 of the RAW
    sha256 digest bytes of the POST body (nostrcheck.me verified)."""
    tags = [["u", url], ["t", method], ["method", method]]
    if payload_b64:
        tags.append(["payload", payload_b64])
    return {
        "id": "",
        "pubkey": pub,
        "kind": 27235,
        "created_at": int(time.time()) if created_at is None else created_at,
        "tags": tags,
        "content": "",
    }


def auth_header(sign_fn, url, method, body_bytes=None, payload_b64=None, pub=""):
    """'Nostr <b64(compact signed 27235)>' — sign_fn is client._sign: it fills
    the pubkey from the loaded identity and returns the signed event, or None
    when no key is loaded. payload_b64 wins over body_bytes (NIP-96 uploads
    hash the FILE, not the multipart body)."""
    if payload_b64 is None and body_bytes is not None:
        payload_b64 = base64.b64encode(hashlib.sha256(body_bytes).digest()).decode()
    event = auth_event(url, method, payload_b64, pub=pub)
    signed = sign_fn(event)
    if signed is None:
        raise Nip96Error("No private key loaded — cannot sign file-server auth")
    raw = json.dumps(signed, separators=(",", ":")).encode()
    return "Nostr " + base64.b64encode(raw).decode()


# -- HTTP plumbing (stdlib only; mirrors uploader.py's redirect-following) ---


def _request(url, method="GET", headers=None, data=None, timeout=_TIMEOUT):
    """Return (status, body_text); never raises on HTTP error codes."""
    req = urllib.request.Request(
        url, method=method, headers={"User-Agent": _UA, **(headers or {})}
    )
    try:
        # GNOSTR-NIP96-PROXY: route through the shared proxy_opener like
        # every other gnostr urllib path (LNURL, NIP-05, media). Bare
        # urlopen reads ambient http_proxy: with Tor ON, proxy_env sets
        # http_proxy=socks5://... for libsoup, urllib cannot speak SOCKS,
        # and tor answers 'Tunnel connection failed: 501 Tor is not an
        # HTTP Proxy' (blade17/flx1 2026-12-19: My Files blank toast).
        from . import proxy_opener

        with proxy_opener.proxy_opener().open(req, timeout=timeout, data=data) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # URLError, timeout, DNS
        raise Nip96Error(f"File server unreachable: {exc}") from exc


def _multipart_body(fields, file_bytes, filename, mime):
    """Multipart/form-data builder; file part field is UPLOAD_FIELD."""
    import uuid

    boundary = uuid.uuid4().hex
    head = [
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="{field_name}"\r\n\r\n{value}\r\n'
        for field_name, value in fields.items()
    ]
    file_head = (
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="{UPLOAD_FIELD}"; filename="{filename}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode()
    body = b"".join(h.encode() for h in head)
    body += file_head + file_bytes + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    return boundary, body


def _get_final(url, redirects=0):
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            return resp.status, resp.geturl()
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308) and redirects < _MAX_REDIRECTS:
            loc = exc.headers.get("Location")
            if loc:
                return _get_final(urllib.parse.urljoin(url, loc), redirects + 1)
        return exc.code, url
    except Exception as exc:
        raise Nip96Error(f"File server unreachable: {exc}") from exc


# -- tag helpers (NIP-94 shape) ----------------------------------------------


def _tag_value(tags, key):
    for tag in tags or []:
        if tag and tag[0] == key and len(tag) > 1:
            return tag[1]
    return None


def _entry_from_nip94(tags):
    """NIP-94 tag list -> flat entry dict the UI renders."""
    size = _tag_value(tags, "size")
    return {
        "ox": _tag_value(tags, "ox") or _tag_value(tags, "x") or "",
        "url": _tag_value(tags, "url") or "",
        "mime": _tag_value(tags, "m") or "",
        "size": int(size) if size and str(size).isdigit() else None,
        "dim": _tag_value(tags, "dim") or "",
        "name": _tag_value(tags, "name") or "",
    }


# -- verbs -------------------------------------------------------------------


def upload_file(server, path, sign_fn, mime=None, max_bytes=None):
    """Upload one local file; return {url, ox, mime, size, dim, sha256}.

    Cap posture: `max_bytes` is the caller's configured cap (GSettings
    upload-max-mb); the server's advertised free-tier cap is enforced on
    top of it. Raises Nip96Error with a user-showable message.
    """
    import os

    size = os.path.getsize(path)
    if max_bytes and size > max_bytes:
        raise Nip96Error(
            f"File is {size // 1024} KB — over the {max_bytes // (1024 * 1024)} MB upload limit"
        )
    server_cap = max_upload_bytes(server)
    if server_cap and size > server_cap:
        raise Nip96Error(
            f"File is {size // 1024} KB — over the server limit ({server_cap // (1024 * 1024)} MB)"
        )
    if not size:
        raise Nip96Error("File is empty")

    with open(path, "rb") as f:
        data = f.read()
    sha_hex = hashlib.sha256(data).hexdigest()
    if not mime:
        mime = _guess_mime(path)
    filename = os.path.basename(path)

    endpoint = api_url(server)
    boundary, body = _multipart_body(
        {"content_type": mime, "size": str(size)}, data, filename, mime
    )
    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        # NIP-96: payload tag = sha256 of the FILE (raw digest bytes, b64) —
        # NOT the multipart body (nostrcheck.me enforces exactly this).
        "Authorization": auth_header(
            sign_fn, endpoint, "POST", payload_b64=base64.b64encode(bytes.fromhex(sha_hex)).decode()
        ),
    }
    status, text = _request(endpoint, method="POST", headers=headers, data=body)
    if status not in (200, 201, 202):
        detail = ""
        try:
            detail = json.loads(text).get("message") or ""
        except Exception:
            pass
        raise Nip96Error(
            f"Upload rejected ({status}){': ' + detail if detail else ''} — see server terms"
        )

    doc = {}
    try:
        doc = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        pass
    nip94 = doc.get("nip94_event") or {}
    entry = _entry_from_nip94(nip94.get("tags"))
    if status == 202 and doc.get("processing_url"):
        # nostrcheck.me re-encodes asynchronously: 202 + processing_url,
        # and the FINAL url is already in the 202 body. Poll (NIP-98 GET —
        # unauthenticated polls 401 there) until the server stops saying
        # "processing"; on any poll failure keep the provisional entry.
        entry = _poll_processing(doc["processing_url"], sign_fn, entry)
    if not entry["url"]:
        raise Nip96Error("Upload succeeded but the server returned no URL")
    entry.setdefault("sha256", sha_hex)
    entry["name"] = filename  # keep the local name for the row title
    if entry["size"] is None:
        entry["size"] = size
    return entry


def _poll_processing(processing_url, sign_fn, provisional, tries=10, delay=2):
    entry = provisional
    for _ in range(tries):
        time.sleep(delay)
        headers = {"Authorization": auth_header(sign_fn, processing_url, "GET")}
        status, text = _request(processing_url, method="GET", headers=headers)
        if status != 200:
            break
        try:
            doc = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            break
        if doc.get("nip94_event"):
            polled = _entry_from_nip94(doc["nip94_event"].get("tags"))
            if polled["url"]:
                entry = polled
        if "processing" not in str(doc.get("message", "")).lower():
            break
    return entry


def list_files(server, sign_fn, page=0, count=50):
    """The account's uploaded files, newest-first-ish (server order).

    Returns [{ox, url, mime, size, dim, name, created_at}]. Raises
    Nip96Error on refusal (empty list is a legitimate 'no files yet').
    """
    endpoint = list_endpoint(server)
    sep = "&" if "?" in endpoint else "?"
    url = f"{endpoint}{sep}page={page}&count={count}"
    headers = {"Authorization": auth_header(sign_fn, url, "GET")}
    status, text = _request(url, method="GET", headers=headers)
    if status != 200:
        raise Nip96Error(
            f"File list unavailable ({status}) — the server may require its web signup"
        )
    try:
        doc = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        raise Nip96Error("File list unavailable — server returned a non-JSON reply")
    files = doc.get("files")
    if not isinstance(files, list):
        files = doc.get("result") if isinstance(doc.get("result"), list) else []
    entries = []
    for item in files:
        if not isinstance(item, dict):
            continue
        entry = _entry_from_nip94(item.get("tags"))
        created = item.get("created_at")
        if entry["url"]:
            entry["created_at"] = (
                int(created) if isinstance(created, (int, float)) else None
            )
            entries.append(entry)
    return entries


def delete_file(server, sign_fn, ox):
    """DELETE $api_url/<ox> (NIP-98). nostrcheck.me-verified: 200, and the
    download URL 404s afterwards."""
    if not ox:
        raise Nip96Error("This file has no server id — cannot delete")
    endpoint = f"{api_url(server).rstrip('/')}/{ox}"
    headers = {"Authorization": auth_header(sign_fn, endpoint, "DELETE")}
    status, _text = _request(endpoint, method="DELETE", headers=headers)
    return status in (200, 201, 204)


# -- tiny utils ---------------------------------------------------------------


def _guess_mime(path):
    import mimetypes

    return mimetypes.guess_type(path)[0] or "application/octet-stream"


def human_size(nbytes):
    if nbytes is None:
        return ""
    size = float(nbytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"
