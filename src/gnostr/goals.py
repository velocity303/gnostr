"""NIP-75 Zap Goals (kind 9041) — core parsing, section filter, progress tally.

Spec: nipw2026-11-zap-goals-v1 (~/Briefcase/gnostr-scopes/
nipw-2026-11-23-proposals.md §P3). Legacy kinds 1344/1345 are dead on
majors (probe 2026-11-26) — this module implements 9041 ONLY, no legacy UI.

House split (mirrors longform.py / zaps/receipt.py): everything here is
GTK-free and deterministically unit-testable; the UI page lives in
gnostr/ui/goals_page.py and the payment plumbing stays in zaps/send.py
(this module only produces the 9734 request via zaps.request.build_9734
with the goal's relays copied VERBATIM, order preserved).

Live-data findings baked in (probe 2026-11-26, tools/probe_goals.py):
  * 9041 support confirmed on nos.lol, relay.damus.io, relay.primal.net,
    nostr.mutiny.lol, nostr.wine (and more); 12-relay survey in probe_out.json.
  * ~11.5% of live goals are MALFORMED (missing the amount or relays tag)
    -> parse_goal returns a GoalCard(malformed=True, closed=None): renders
    degraded, never zappable, never raises. Live variants found: 3/26 with
    NEITHER tag (bare 9041s) + 1/26 zap-stream amount as decimal sats
    ("0.28782390657220996") instead of NIP-75 integer msat — a float amount
    is malformed in v1 (contract requires int-msat; leniency is a
    post-E2E decision, and it is exactly why the vendored nos.lol sample
    fixture has 4 malformed goals, not 3).
  * Receipts observed on goal relays for goal-targeted zaps: 61/61 are
    kind 9735 with the goal id in the TOP-LEVEL e tag; the amount lives in
    the nested 9734 (description tag JSON) 'amount' tag, in msat. NO kind
    10000 receipts were ever observed live — the spec's "10000" wording is
    superseded by the observed 9735 e-tag form (report §3).
"""

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass

from . import nostr_utils
from .zaps import request as zap_request

KIND_GOAL = 9041
KIND_ZAP_REQUEST = 9734
KIND_ZAP_RECEIPT = 9735
KIND_DELETE = 5
# Addressable-event kind prefix an article goal's a-tag must name to be
# offered in the article view (nipw2026-1210-article-goals-v1).
ARTICLE_KIND_PREFIX = "30023:"

# Section page size mirrors the articles section (30/page/relay).
GOAL_FEED_LIMIT = 30
# Capped local scan for the opt-in row gate (same posture as articles C2).
GOAL_EVIDENCE_SCAN = 100

_HEX64 = re.compile(r"^[0-9a-f]{64}$")

# ---------------------------------------------------------------------------
# Progress-tally feature flag (spec: "implemented behind a flag until the
# live receipt-form E2E settles"). SETTLED 2026-12-10 (nipw2026-1210-
# article-goals-v1 E2E, tools/probe_article_goals.py): the flag now defaults
# ON; the env var only switches it OFF (explicit "0|false|no|off"). Evidence:
#   * gnostr's goal-form 9734 (goal id e-tag, goal relays copied verbatim)
#     accepted by a live public LNURLp leg (E2E script, leg A);
#   * the tally's receipt form re-observed LIVE today: 9735 with the goal id
#     in the TOP-LEVEL e tag, msat in the nested 9734 'amount' tag
#     (1 receipt re-observed on nos.lol via the #e REQ, matching the
#     61/61 form from the 2026-11-26 survey).
TALLY_ENV_VAR = "GNOSTR_GOALS_TALLY"
_TALLY_OFF = ("0", "false", "no", "off")


def tally_enabled() -> bool:
    """True UNLESS GNOSTR_GOALS_TALLY explicitly disables it. Default ON
    since the live goal-zap E2E settled 2026-12-10 (see block above); the
    env var survives as the kill-switch (0|false|no|off)."""
    return str(os.environ.get(TALLY_ENV_VAR, "")).strip().lower() not in _TALLY_OFF


# ---------------------------------------------------------------------------
# GoalCard
# ---------------------------------------------------------------------------


@dataclass
class GoalCard:
    """A parsed kind-9041 goal.

    malformed: the amount OR the relays tag is missing (~12% live). A
      malformed card carries closed=None (state unknowable — no closed_at
      semantics apply), goal_relays=() and is never zappable.
    closed: bool | None — well-formed goals: closed_at <= now -> True;
      malformed -> None (unknown, per contract).
    multi_beneficiary: a ["zap", ...] tag is present (NIP-57 App. G
      beneficiary split required to zap it). gnostr's lnurl path
      (zaps/send.py ZapFlow) is single-recipient — no zap-tag split — so
      such goals render READ-ONLY (spec §Open questions answer, recorded).
    goal_relays: exact string tuple from the ["relays", ...] tag, in tag
      order, UN-normalized (live goals carry trailing slashes; the zap
      relays copy preserves them verbatim).
    a: addressable-event address from the ["a", "kind:pk:d"] tag
      (nipw2026-1210-article-goals-v1). YakiHonne emits exactly
      ["a", "30023:<pubkey>:<d>"] for article goals; NIP-75 allows goals
      without it (standalone) and with other kind prefixes — both stay
      fully valid goals, only article_address filters them.
    """

    id: str
    pubkey: str
    created_at: int
    amount_msat: int | None
    goal_relays: tuple
    summary: str | None = None
    image: str | None = None
    closed_at: int | None = None
    closed: bool | None = False
    malformed: bool = False
    multi_beneficiary: bool = False
    a: str | None = None

    @property
    def zappable(self) -> bool:
        """Zap button gate: well-formed, open, single-beneficiary."""
        return (
            not self.malformed
            and self.closed is False
            and not self.multi_beneficiary
            and bool(self.goal_relays)
        )

    @property
    def article_address(self) -> str | None:
        """The a-tag address iff it targets a kind-30023 article. A goal
        whose a-tag names any other kind prefix (e.g. "30009:...") is still
        a valid standalone goal but is NEVER offered as an article goal
        (spec acceptance: parsed, never offered)."""
        if self.a and self.a.startswith(ARTICLE_KIND_PREFIX):
            return self.a
        return None


def _tag_values(tags, name):
    for t in tags:
        if isinstance(t, list) and len(t) >= 2 and t[0] == name:
            return [str(v) for v in t[1:] if isinstance(v, str) and v]
    return []


def _tag_value(tags, name):
    vals = _tag_values(tags, name)
    return vals[0] if vals else ""


def _tag_int(tags, name):
    raw = _tag_value(tags, name)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def parse_goal(ev, now=None) -> GoalCard | None:
    """Parse a kind-9041 event into a GoalCard. None for a non-goal or an
    event without a hex64 pubkey (not renderable at all). NEVER raises on
    live junk: a missing amount or relays tag yields GoalCard(malformed=
    True, closed=None) so the UI can show the degraded state instead of
    dropping the row silently (the whole point of the 9041-only posture)."""
    try:
        if not isinstance(ev, dict) or ev.get("kind") != KIND_GOAL:
            return None
        pubkey = str(ev.get("pubkey") or "")
        if not _HEX64.match(pubkey):
            return None
        eid = str(ev.get("id") or "")
        if not _HEX64.match(eid):
            eid = nostr_utils.compute_event_id(ev)
        tags = ev.get("tags") or []
        a = _tag_value(tags, "a") or None

        goal_relays = tuple(_tag_values(tags, "relays"))
        amount_msat = _tag_int(tags, "amount")
        closed_at = _tag_int(tags, "closed_at")
        multi_beneficiary = any(
            isinstance(t, list) and len(t) >= 2 and t[0] == "zap" for t in tags
        )

        malformed = amount_msat is None or not goal_relays
        if now is None:
            now = int(time.time())
        closed = None if malformed else (closed_at is not None and closed_at <= now)

        image = _tag_value(tags, "image")
        if not image.startswith("https://"):
            image = None  # https-only policy (house rule, longform.py)

        return GoalCard(
            id=eid,
            pubkey=pubkey,
            created_at=int(ev.get("created_at") or 0),
            amount_msat=amount_msat,
            goal_relays=goal_relays,
            summary=_tag_value(tags, "summary") or None,
            image=image,
            closed_at=closed_at,
            closed=closed,
            malformed=malformed,
            multi_beneficiary=multi_beneficiary,
            a=a,
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Opt-in section subscription (spec code_contract shape)
# ---------------------------------------------------------------------------


def goal_feed_filter(authors, limit: int = GOAL_FEED_LIMIT) -> dict:
    """Opt-in goals-section live REQ filter (code_contract verbatim shape):
    {"kinds": [9041], "authors": [followed...], "limit": N}. The main
    kind-1 feed subs are never broadened (agentic-flood posture)."""
    return {"kinds": [KIND_GOAL], "authors": list(authors), "limit": int(limit)}


def goal_sub_id() -> str:
    return "nipw1123_goals"


# ---------------------------------------------------------------------------
# Article-goal binding (nipw2026-1210-article-goals-v1)
# ---------------------------------------------------------------------------


def event_goal_address(ev) -> str:
    """a-tag address of a raw 9041 event ("" when absent). Client-side
    match filter for relay responses — defense in depth against relays
    that accept but ignore the #a REQ filter."""
    if not isinstance(ev, dict) or ev.get("kind") != KIND_GOAL:
        return ""
    return _tag_value(ev.get("tags") or [], "a")


def article_goal_filter(address: str, limit: int = 10) -> dict:
    """REQ filter for goals bound to one article address
    ("30023:<pk>:<d>"). Live-probed 2026-12-10: relay.primal.net indexes
    #a on 9041 (publish + REQ round-trip verified); nos.lol accepts the
    filter (EOSE, no NOTICE). Responses are STILL filtered client-side via
    event_goal_address — some relays accept unknown tag filters silently
    and ignore them."""
    return {"kinds": [KIND_GOAL], "#a": [str(address)], "limit": int(limit)}


def article_goal_sub_id(address: str) -> str:
    digest = hashlib.sha256(str(address).encode()).hexdigest()[:16]
    return f"nipw1210_ag_{digest}"


def build_goal_event(
    pubkey,
    amount_msat,
    relays,
    content="",
    closed_at=None,
    a=None,
    summary=None,
    image=None,
    created_at=None,
) -> dict:
    """Unsigned kind-9041 template (the client signs it). Tag order is
    byte-exact to the spec test vector: amount, relays, closed_at, a,
    then optional summary/image. relays is the goal's own relays tag —
    the zap flow copies it verbatim (house rule)."""
    tags = [
        ["amount", str(int(amount_msat))],
        ["relays", *[str(r) for r in relays]],
    ]
    if closed_at is not None:
        tags.append(["closed_at", str(int(closed_at))])
    if a:
        tags.append(["a", str(a)])
    if summary:
        tags.append(["summary", str(summary)])
    if image:
        tags.append(["image", str(image)])
    return {
        "pubkey": pubkey,
        "kind": KIND_GOAL,
        "created_at": int(created_at) if created_at else int(time.time()),
        "tags": tags,
        "content": content,
    }


def build_goal_deletion(goal_id: str) -> dict:
    """Unsigned kind-5 deletion of a goal — YakiHonne's exact form:
    ["e", goal_id], ["k", "9041"]. _sign fills the pubkey from my_pubkey
    (house contract); created_at is a required event field, so the builder
    must set it (a missing one makes sign_event fail outright)."""
    return {
        "kind": KIND_DELETE,
        "created_at": int(time.time()),
        "tags": [["e", str(goal_id)], ["k", str(KIND_GOAL)]],
        "content": "",
    }


# ---------------------------------------------------------------------------
# Zap-to-goal (NIP-57 request for a 9041 target)
# ---------------------------------------------------------------------------


def goal_zap_relays(card: GoalCard) -> list:
    """The zap request's relays tag: the goal's relays tag copied VERBATIM
    — same strings, same order, no dedupe, no trailing-slash normalization
    (spec §Zap-to-goal: "the relays tag copied VERBATIM ... unit-assert")."""
    return list(card.goal_relays)


def build_goal_zap_request(
    sender_pubkey: str,
    card: GoalCard,
    lnurl: str,
    amount_msat: int,
    content: str = "",
    priv_key: str | None = None,
) -> dict:
    """NIP-57 9734 zap request targeting a goal (spec §Zap-to-goal):
    recipient = the GOAL AUTHOR (spec §Recipient: zap the goal author's
    lnurl — no goal-addressed lnurl exists in the wild), e tag = the goal's
    event id (k tag names the zapped kind, 9041), relays copied VERBATIM
    from the goal's relays tag. NIP-57: the 9734 is never itself published
    — its relays tag is where the recipient's LNURL server publishes the
    9735 receipt, which is exactly where goal progress is read. Payment
    orchestration (LUD-18 -> pay) stays in zaps/send.py ZapFlow; its
    relays_override carries the same verbatim copy so the request ZapFlow
    sends to the callback matches this builder byte-for-byte."""
    if not card.zappable:
        raise ValueError(
            "goal is not zappable (malformed/closed/"
            "multi-beneficiary goals are read-only)"
        )
    request = zap_request.build_9734(
        sender_pubkey,
        card.pubkey,
        amount_msat,
        lnurl,
        goal_zap_relays(card),
        event=(card.id, KIND_GOAL),
        comment=content if content else "Zap!",
        priv_key_hex=priv_key,
    )
    if request is None:
        # build_9734 -> sign_event returns None when ECDSA is unavailable.
        raise ValueError("could not sign the goal zap request")
    return request


# ---------------------------------------------------------------------------
# Progress tally — receipts observed on the goal's own relays
# ---------------------------------------------------------------------------


def goal_receipts_filter(goal_id: str, limit: int = 50) -> dict:
    """REQ shape for a goal's zap receipts (OBSERVED 2026-11-26 form: the
    receipts land on the goal's relays as kind 9735 with the goal id in the
    top-level e tag). NOTE: the "#e" tag-filter form has not been live-
    verified against relays — settling it is part of the deferred E2E."""
    return {"kinds": [KIND_ZAP_RECEIPT], "#e": [goal_id], "limit": int(limit)}


def goal_receipts_sub_id(goal_id: str) -> str:
    return f"nipw1123_grc_{goal_id[:16]}"


def goal_receipt_matches(receipt, goal_id: str) -> bool:
    """Structural match (OBSERVED receipt form, 61/61 on 2026-11-26 probe):
    kind 9735 AND the goal id in the TOP-LEVEL e tag. A receipt whose id
    equals the goal id never matches (id != e tag)."""
    if not isinstance(receipt, dict) or receipt.get("kind") != KIND_ZAP_RECEIPT:
        return False
    for t in receipt.get("tags") or []:
        if isinstance(t, list) and len(t) >= 2 and t[0] == "e" and t[1] == goal_id:
            return True
    return False


def receipt_amount_msat(receipt) -> int | None:
    """Zap amount (msat) of a 9735 receipt. Observed form (probe 2026-11-26):
    the nested 9734 sits in the 'description' tag as JSON and carries the
    msat 'amount' tag; top-level 'amount' kept as a lenient fallback (never
    seen live). None -> unparseable -> the tally skips it and reports."""
    if not isinstance(receipt, dict):
        return None
    tags = receipt.get("tags") or []
    for t in tags:
        if isinstance(t, list) and len(t) >= 2 and t[0] == "description":
            try:
                inner = json.loads(t[1])
            except Exception:
                continue
            if isinstance(inner, dict) and inner.get("kind") == KIND_ZAP_REQUEST:
                amt = _tag_int(inner.get("tags") or [], "amount")
                if amt is not None:
                    return amt
    return _tag_int(tags, "amount")


@dataclass
class GoalProgress:
    """Tally result for one goal. sum_msat counts every matched, amount-
    parseable receipt within the closed_at cutoff; unparseable amounts are
    skipped and counted in skipped (reported, never silently zeroed)."""

    goal_id: str
    amount_msat: int
    sum_msat: int
    matched: int
    skipped: int

    @property
    def progress_pct(self) -> int:
        if self.amount_msat <= 0:
            return 100
        return min(100, round(self.sum_msat * 100 / self.amount_msat))


def tally_goal_progress(card: GoalCard, receipts) -> GoalProgress | None:
    """Progress tally for a goal from a candidate receipt list (the UI
    gathers 9735s from the goal relays / local DB; this function is pure).

    closed_at CUTOFF (spec §Progress tally): a receipt counts iff
    created_at <= closed_at (the ±1s boundary test: the earlier lands).
    Malformed goals (no amount) get None — there is no target to divide by.
    Signature validation of each receipt stays in the ingest path
    (zaps/receipt.py verify_zap_receipt) — this tally is structural only,
    matching the spec's SUM-of-receipts wording."""
    if card.malformed or not card.amount_msat:
        return None
    total = 0
    matched = 0
    skipped = 0
    for r in receipts or []:
        if not goal_receipt_matches(r, card.id):
            continue
        closed_at = card.closed_at
        if closed_at is not None and int(r.get("created_at") or 0) > closed_at:
            continue  # post-close receipt: never counted
        amt = receipt_amount_msat(r)
        if amt is None:
            skipped += 1
            continue
        total += amt
        matched += 1
    return GoalProgress(
        goal_id=card.id,
        amount_msat=card.amount_msat,
        sum_msat=total,
        matched=matched,
        skipped=skipped,
    )


def tally_verified_zaps(card: GoalCard, rows) -> GoalProgress | None:
    """Progress tally from the VERIFIED-zap rows (Database.zaps_for_event
    -> the `zaps` table). Gate decision F1 (tally wiring card): the feed
    table can NEVER answer the tally — NostrClient._handle_event routes
    every 9735 to the verification queue and returns, so kind 9735 never
    reaches get_feed_kind; the verified receipt persists only in `zaps`
    (PK event_id, bolt11-deduped, msat decoded from the invoice at
    ingest). The per-goal candidates are therefore db.zaps_for_event(
    card.id) rows: already signature-verified and relay-echo deduped.

    `ts` is the 9735's created_at, so the closed_at cutoff semantics are
    identical (count iff ts <= closed_at). A row whose amount is missing
    or non-positive is counted in `skipped`, never silently zeroed.

    NOTE for any FUTURE live relay gather via goal_receipts_filter: the
    same receipt is echoed by 5-6 goal relays (verified live 2026-11-26),
    so receipts MUST be deduped by event id across relays, and 26% of
    live receipts (16/61) have an inner-9734 WITHOUT an amount tag — the
    amount lives only in the bolt11 invoice. tally_goal_progress already
    skips those; a gather must add the invoice-decoded amount as a
    fallback (the zaps-table path reads it decoded at ingest, which is
    why it is the shipped source)."""
    if card.malformed or not card.amount_msat:
        return None
    total = 0
    matched = 0
    skipped = 0
    closed_at = card.closed_at
    for r in rows or []:
        try:
            amt = int(r.get("msat") or 0)
        except (TypeError, ValueError):
            amt = 0
        if amt <= 0:
            skipped += 1
            continue
        if closed_at is not None and int(r.get("ts") or 0) > closed_at:
            continue  # post-close receipt: never counted
        total += amt
        matched += 1
    return GoalProgress(
        goal_id=card.id,
        amount_msat=card.amount_msat,
        sum_msat=total,
        matched=matched,
        skipped=skipped,
    )
