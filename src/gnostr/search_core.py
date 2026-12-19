"""search_core — query classifier + result-quality core (search-ux-v1 §8 P1).

Pure stdlib (no gi, no network): the classifier (§2.1), the NIP-50 REQ-frame
builder (§2.2/§2.3), the tokenizer + highlighter (§3.3), match verification +
precision scoring (§5.2), mute drop (§5.1) and profile-enrichment selection
(§3.2) are deterministic pure logic so the spec vectors §9.1–§9.4 run tier-1
without GTK or relays. The wire contract lives in docs/specs/search-ux-v1.md;
the client (client.search_text / search_lookup) is the only consumer of the
REQ builders, the dialog consumes the highlight/enrichment helpers.

Hard rules inherited from the spec (do not regress):
  * filters NEVER carry ``offset`` — searchnos hard-CLOSEs on it (§7).
  * one REQ frame carries ONE filter object (§7).
"""

import hashlib
import json
import re
from collections import deque

from . import nostr_utils as nu

# --- §2.1 query classifier ---------------------------------------------------


_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def classify_query(q):
    """Classify a raw query string (§2.1 table, first match wins). Returns:

    {"mode": "person", "hex": pk}                       npub1…/nprofile1…
    {"mode": "id-or-pubkey", "hex": id}                bare 64-hex
    {"mode": "note-id", "hex": id}                     note1…
    {"mode": "addressable", "kind": k, "d": d,
                           "pubkey": pk}               naddr1…
    {"mode": "text", "query": raw}                     everything else —
                                                       INVALID bech32
                                                       falls through here
    """
    raw = (q or "").strip()
    if not raw:
        return {"mode": "text", "query": ""}
    low = raw.lower()
    if low.startswith("npub1") or low.startswith("nprofile1"):
        hex_pk = nu.npub_to_hex(raw)
        if not hex_pk:
            dec = nu.decode_nprofile(raw)
            hex_pk = dec[0] if dec else None
        if hex_pk:
            return {"mode": "person", "hex": hex_pk}
    elif low.startswith("note1"):
        hex_id = nu.decode_note(raw)
        if hex_id:
            return {"mode": "note-id", "hex": hex_id}
    elif low.startswith("naddr1"):
        dec = nu.decode_naddr(raw)
        if dec:
            kind, pubkey, d_tag, _relays = dec
            return {"mode": "addressable", "kind": kind, "d": d_tag, "pubkey": pubkey}
    elif _HEX_RE.match(raw):
        return {"mode": "id-or-pubkey", "hex": raw.lower()}
    return {"mode": "text", "query": raw}


def lookup_stages(cls):
    """REQ filter stages for a classified identifier (§2.1). Each stage is a
    single filter object (one REQ frame per relay per stage, §7). Returns
    ``(stages, sequential)``: when ``sequential`` is True stage N+1 is only
    sent if stage N came back empty (the 64-hex 'event id or pubkey' case);
    otherwise every stage is sent at once (person: profile + recent notes).
    """
    mode = cls.get("mode")
    if mode == "person":
        pk = cls["hex"]
        return (
            [
                {"kinds": [0], "authors": [pk], "limit": 1},
                {"kinds": [1], "authors": [pk], "limit": 20},
            ],
            False,
        )
    if mode == "id-or-pubkey":
        h = cls["hex"]
        return (
            [
                {"ids": [h], "limit": 1},
                {"kinds": [0], "authors": [h], "limit": 1},
            ],
            True,
        )
    if mode == "note-id":
        return ([{"ids": [cls["hex"]], "limit": 1}], False)
    if mode == "addressable":
        return (
            [
                {
                    "kinds": [cls["kind"]],
                    "#d": [cls["d"]],
                    "authors": [cls["pubkey"]],
                    "limit": 1,
                }
            ],
            False,
        )
    return ([], False)


# --- §2.2/§2.3 text-search REQ frame -----------------------------------------

# kind-chip name -> kinds filter (None = no kinds field: "All").
KIND_CHIPS = {"all": None, "people": [0], "notes": [1], "articles": [30023]}
# since-chip name -> seconds window (None = no since field: "Any time").
SINCE_CHIPS = {"any": None, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}


def search_sub_id(query, kind_chip, since_chip, page=1):
    """§2.2 sub_id scheme: ``gsearch:<8-hex sha256(query|chips)>:p<page>`` —
    deterministic per (query, chips, page) so the client can drop late frames
    from superseded queries without touching relay_router internals."""
    h = hashlib.sha256(f"{query}|{kind_chip}|{since_chip}".encode("utf-8")).hexdigest()[
        :8
    ]
    return f"gsearch:{h}:p{page}"


def build_text_req(
    query, kind_chip="notes", since_chip="any", now=None, page=1, limit=50
):
    """Build the exact (sub_id, filter) pair for a NIP-50 text query (§9.2
    vector: query='bitcoin node', chips notes/7d, now=1797110000 ->
    ('gsearch:887869cc:p1',
     {'kinds': [1], 'search': 'bitcoin node', 'since': 1796505200,
      'limit': 50})). Never emits 'offset' (§7 hard rule)."""
    kinds = KIND_CHIPS[kind_chip]
    delta = SINCE_CHIPS[since_chip]
    filt = {}
    if kinds is not None:
        filt["kinds"] = list(kinds)
    filt["search"] = query
    if delta is not None:
        import time as _time

        filt["since"] = (now if now is not None else int(_time.time())) - delta
    filt["limit"] = limit
    return search_sub_id(query, kind_chip, since_chip, page), filt


def chip_for_kinds(kinds):
    """Map a kinds list (search_text kwarg) to its §2.2 chip name."""
    if kinds is None:
        return "notes"  # the dialog default chip (spec §2.2)
    for name, k in KIND_CHIPS.items():
        if k == list(kinds):
            return name
    return "all" if not kinds else "k" + ",".join(str(x) for x in kinds)


def chip_for_since(since, now):
    """Map a since timestamp to its §2.2 chip name (±60 s tolerance so the
    chips built a second apart still hash identically); an arbitrary since
    gets a deterministic 's<ts>' token."""
    if since is None:
        return "any"
    delta = now - since
    for name, d in SINCE_CHIPS.items():
        if d is not None and abs(d - delta) <= 60:
            return name
    return f"s{since}"


# --- §3.3 tokenizer + highlight ----------------------------------------------

# Stopwords per §3.3 ("the,and,with,for,how,what…"): the enumerated set plus
# the same-class single-word fillers. Deliberately small — a search box is not
# a search engine.
STOPWORDS = frozenset(
    "the and with for how what a an of to in on is it this that are was".split()
)

_SPLIT_RE = re.compile(r"\W+")


def tokenize_query(q):
    """§3.3: lowercase, split on whitespace/punctuation, drop tokens <3 chars
    and stopwords. Returns the token list used by BOTH verification (§5.2) and
    highlighting (§3.3)."""
    out = []
    for tok in _SPLIT_RE.split((q or "").lower()):
        if len(tok) >= 3 and tok not in STOPWORDS:
            out.append(tok)
    return out


def xml_escape(text):
    """Pango/XML escape (& < >). Same set GLib.markup_escape_text applies;
    kept local so this module stays gi-free."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _strip_md(text):
    """Plain-text render of the markdown-lite subset (markup.py is the single
    source of truth for the subset; this only removes the markers)."""
    from .markup import strip_emphasis

    return strip_emphasis(text)


def highlight(text, tokens, max_matches=3, preview_width=120):
    """§3.3: plain/markdown-lite text in, Pango markup out. Case-insensitive
    WHOLE-WORD token matches wrapped in <b> (original case preserved), markup
    escaped first, capped at the first ``max_matches``; the preview window is
    centered on the first match (ellipsis when clipped). §9.4 vector:
    highlight('a bitcoin Node today', ['node']) ==
    'a bitcoin <b>Node</b> today'."""
    plain = _strip_md(text or "")
    matches = []
    if tokens:
        pat = re.compile(
            r"\b("
            + "|".join(re.escape(t) for t in sorted(set(tokens), key=len, reverse=True))
            + r")\b",
            re.IGNORECASE,
        )
        matches = list(pat.finditer(plain))
    first = matches[0].start() if matches else None
    if first is None or len(plain) <= preview_width:
        start, end = 0, len(plain)
    else:
        start = max(0, first - preview_width // 2)
        end = min(len(plain), start + preview_width)
        start = max(0, end - preview_width)
    parts, pos, count = [], start, 0
    for m in matches:
        if count >= max_matches:
            break
        if m.start() < start or m.end() > end:
            continue
        parts.append(xml_escape(plain[pos : m.start()]))
        parts.append("<b>" + xml_escape(m.group(0)) + "</b>")
        pos = m.end()
        count += 1
    parts.append(xml_escape(plain[pos:end]))
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(plain) else ""
    return prefix + "".join(parts) + suffix


def preview_markup(ev, tokens):
    """Row preview markup for a result event: kind 0 previews the profile
    about/name field, everything else the content (§3.3/§3.2 wireframe)."""
    text = ev.get("content") or ""
    if ev.get("kind") == 0:
        try:
            prof = json.loads(text)
        except Exception:
            prof = {}
        text = str(prof.get("about") or prof.get("name") or "")
    else:
        text = text.strip().splitlines()[0] if text.strip() else ""
    return highlight(text, tokens)


# --- §5.2 match verification + precision scoring ------------------------------


def event_matches(ev, tokens):
    """§5.2: keep an event only if ≥1 query token occurs case-insensitively
    in its content (kind 0: name/display_name/about). Zero tokens (garbage
    query) means NOTHING can satisfy '≥1 token' — every event is unverified
    and dropped (this is what makes '!!!@@@###' against ditto.pub show 0
    rows, spec acceptance)."""
    if not tokens:
        return False
    if ev.get("kind") == 0:
        try:
            prof = json.loads(ev.get("content") or "{}")
        except Exception:
            prof = {}
        hay = " ".join(
            str(prof.get(k) or "") for k in ("name", "display_name", "about")
        ).lower()
    else:
        hay = (ev.get("content") or "").lower()
    return any(t in hay for t in tokens)


class PrecisionScorer:
    """§5.2: rolling per-relay precision (kept/received over the last 2
    pages). Arms the low-precision flag once a relay has sent ≥20 events and
    its rolling precision is <0.2 — the C3 defense (ditto.pub answers
    everything). §9.3 vector: 20 received / 3 kept -> 0.15 -> flagged."""

    WINDOW = 2
    MIN_EVENTS = 20
    THRESHOLD = 0.2

    def __init__(self):
        self._pages = {}  # relay url -> deque[(received, kept)], maxlen 2

    def record(self, relay, received, kept):
        dq = self._pages.setdefault(relay, deque(maxlen=self.WINDOW))
        dq.append((received, kept))

    def precision(self, relay):
        dq = self._pages.get(relay)
        if not dq:
            return None
        recv = sum(r for r, _ in dq)
        kept = sum(k for _, k in dq)
        return (kept / recv) if recv else None

    def is_low_precision(self, relay):
        dq = self._pages.get(relay)
        if not dq:
            return False
        recv = sum(r for r, _ in dq)
        p = self.precision(relay)
        return p is not None and recv >= self.MIN_EVENTS and p < self.THRESHOLD


# --- §5.1 mute drop -----------------------------------------------------------


def muted_pubkeys(db):
    """§5.1: the drop set is mute_state p ∪ every friend-bridge list's p
    (mute-ux-v1 §3.1/§3.3). Guarded: a missing/odd db shape never breaks a
    search."""
    muted = set()
    try:
        muted |= set((db.get_mute_state() or {}).get("p") or ())
    except Exception:
        pass
    try:
        for rec in db.get_friend_mute_lists() or []:
            try:
                st = json.loads(rec.get("state") or "{}")
                muted |= set(st.get("p") or ())
            except Exception:
                pass
    except Exception:
        pass
    return muted


def quality_filter(events, tokens, muted):
    """§5.1 mute drop then §5.2 match verification. Returns the kept events
    (newest-first order of the input preserved)."""
    kept = []
    for ev in events:
        pk = ev.get("pubkey")
        if pk and pk in muted:
            continue
        if event_matches(ev, tokens):
            kept.append(ev)
    return kept


# --- §3.2 profile enrichment ---------------------------------------------------


def authors_to_enrich(events, db, cap=50):
    """§3.2: distinct result authors with NO local profile, capped at 50
    (the batch REQ limit). Rows render immediately with the shortened-handle
    placeholder; the batch kind-0 REQ fills them in place."""
    seen, out = set(), []
    for ev in events:
        pk = ev.get("pubkey")
        if not pk or pk in seen:
            continue
        seen.add(pk)
        try:
            known = bool(db.get_profile(pk))
        except Exception:
            known = True
        if not known:
            out.append(pk)
            if len(out) >= cap:
                break
    return out
