# NIP-96 file servers — gnostr binding notes (GNOSTR-FILES)

Status: implemented in `src/gnostr/nip96.py` (protocol) +
`src/gnostr/ui/my_files_page.py` (My Files shelf). First target server:
`https://nostrcheck.me` (operated by us; free). The layer is a small
interface — `discover / upload / list / delete` — so a Blossom (NIP-71)
backend can be added beside it later without touching the UI.

All server-behavior facts below were live-verified against
nostrcheck.me on 2026-12-18 (throwaway NIP-98 signer; server accepts any
key). They deviate from the letter of NIP-96 in three places; the client
follows the SERVER, since it is the deployment that must accept our
requests.

## well-known

- `/.well-known/nostr/nip96.json` → `api_url = https://cdn.nostrcheck.me`
- `plans.free.max_byte_size = 104857600` (100 MB) — the client caps with
  the stricter of server plan vs `upload-max-mb` GSettings (default 20 MB)
  BEFORE any bytes go on the wire.

## upload (POST api_url)

- Multipart form field name: `file`.
- NIP-98 `Authorization: Nostr <b64(signed kind-27235)>`; tags
  `u=<api_url>`, `t=POST`, `payload=base64(sha256(FILE BYTES))` —
  **file hash, not multipart-body hash** (body-hash variant gets
  `401 "Auth header payloa… mismatch"`).
- Small/simple files return `200 {"status":200,"nip94_event":{…}}`.
- Re-encode jobs (PNG → WebP) return `202 "File enqueued for processing"`
  + `processing_url`; the 202 body ALREADY carries the final `.webp` URL
  and `ox` (original sha256 hex). Poll `processing_url` with a NIP-98 GET
  (unauthenticated polls 401) until it stops reporting "processing".

## list

- Spec says `GET $api_url?page=x&count=y` — on nostrcheck.me that serves
  HTML. The real endpoint is `GET https://nostrcheck.me/api/v2/media?page=x&count=y`
  (401 without NIP-98; 200 with). Encoded in `_LIST_OVERRIDES` keyed by
  host; conformant servers keep the spec fallback.
- Response shape: `{"files":[{"fileid", "created_at", "tags":[NIP-94]}]}`;
  rows without a `url` tag are skipped.

## delete

- `DELETE $api_url/<ox>` with NIP-98 → 200. The file disappears from the
  list immediately; the CDN download URL may keep serving for ~10–15 s
  (edge cache), then 404s. Treat LIST as the authority, not instant 404.

## fetching uploaded URLs

- `cdn.nostrcheck.me` returns 403 to a default `Python-urllib` User-Agent.
  Browser/GTK fetches are fine; any scripted check needs a UA header.
