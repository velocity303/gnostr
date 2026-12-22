"""relay-roles-v2 §5: error-quieting — every refusal maps to exactly ONE
pre-filtered visible outcome (badge / one toast / silent), never a storm.

The OK-rejection buckets themselves live in ``failure_copy.classify_rejection``
(legible-failures-v1) and are NOT re-implemented here; this layer only decides
visibility per §5's table:

    refusal            badge            visible outcome
    blocked:           Blocked          one toast; repeated => suggest removing
                                        the relay from Write + out of fan-out
    payment required   Payment          badge (fee from cached NIP-11)
    auth-required:     Sign-in needed   one toast; failed read-auth round also
                                        skips reads for the session
    rate-limited:      —                one toast per relay per 10 min
    unsupported kind   —                one toast + exclude that kind from the
                                        relay for the session
    duplicate:         —               silent (no badge, no exclusion, no
                                        retry; the calm one-shot 'Already
                                        posted' card is legible-failures-v1's
                                        pinned treatment and stays)
    pow:               PoW needed       excluded from default write fan-out
                                        until the user opts the relay back in
    timeout            —               existing backoff; the settle fires only
                                        after retries are exhausted (client
                                        sweep), so there is no per-retry noise

Badges merge live observations (this module) with cached NIP-11 flags via
``relay_sentinel.cached_capability`` — cache-only, never a network call on a
hot path (spec §5: "no new network calls on hot paths").

GTK-free and clock-injectable so the whole table is testable without gi.
"""

import re
import time

# One toast per relay per 10 min for rate-limited refusals (spec §5 row 4).
RATE_LIMIT_TOAST_WINDOW_S = 600.0
# FEED-BACKOFF: the same §5-row-4 bucket also carries the relay's backoff
# hint ('rate-limited: quota exceeded; retry in Ns'). The toast behavior is
# unchanged; the parsed hint additionally arms a per-relay backoff deadline
# in the client (park, do not burst). N is clamped to [MIN, MAX]; a
# rate-limit refusal with no parseable hint gets the default.
RATE_LIMIT_RETRY_RE = re.compile(r"retry in (\d+)s")
RATE_LIMIT_BACKOFF_DEFAULT_S = 5
RATE_LIMIT_BACKOFF_MIN_S = 1
RATE_LIMIT_BACKOFF_MAX_S = 30
# req-budget-v1 §6.2: the subscription-path NOTICE surfacing shares this 10-min
# per-relay window (same throttle QUIET5 introduced). The classification table is
# SEPARATE (§6.3: publish-path vs subscription-path must not merge) — only the
# window length and the timer pattern are shared.
SUB_LIMIT_TOAST_WINDOW_S = RATE_LIMIT_TOAST_WINDOW_S
# Repeated blocked refusals => suggest removing the relay from Write and keep
# it out of the write fan-out until the user re-enables it (card §5 item 3).
BLOCKED_SUSPEND_THRESHOLD = 3

# Plain-language badge labels (spec §4.2 vocabulary: no protocol terms).
BADGE_BLOCKED = "Blocked"
BADGE_SIGNIN = "Sign-in needed"
BADGE_PAYMENT = "Payment"
BADGE_POW = "PoW needed"
# Fixed display order so a row's badges never shuffle between refreshes.
BADGE_ORDER = (BADGE_BLOCKED, BADGE_SIGNIN, BADGE_PAYMENT, BADGE_POW)


def _norm(url):
    return (url or "").rstrip("/")


def classify(message):
    """§5 bucket for an OK message: failure_copy's buckets plus the one
    distinction §5 needs that classify_rejection does not make — ``pow:``
    (NIP-13 difficulty refusal) is its own quiet-layer signal so the relay
    can get the PoW badge and leave the default write fan-out. The
    classify_rejection buckets themselves are untouched (card scope guard)."""
    msg = (message or "").lower()
    if (
        msg.startswith("pow:")
        or "pow required" in msg
        or "proof of work" in msg
        or "proof-of-work" in msg
    ):
        return "pow"
    from . import failure_copy

    return failure_copy.classify_rejection(message)


def classify_sub_notice(message):
    """req-budget-v1 §6.1: subscription-path NOTICE classification. A NOTICE
    matching 'too many concurrent' / 'concurrent reqs' / 'rate limit' is a
    ``sub_limit`` event (the relay refused a REQ for a sub we believed open).
    SEPARATE table from classify()/failure_copy (§6.3: publish-path and
    subscription-path must not merge) — only the surfacing window is shared.
    Returns 'sub_limit' or None."""
    msg = (message or "").lower()
    if (
        "too many concurrent" in msg
        or "concurrent reqs" in msg
        or "concurrent req" in msg
        or "rate limit" in msg
    ):
        return "sub_limit"
    return None


def rate_limit_backoff_s(message):
    """FEED-BACKOFF: seconds of backoff a rate-limit refusal asks for.

    The §5-row-4 bucket ('rate-limited:' / '1:' / 'too many') additionally
    carries a 'retry in Ns' hint on buzz-style relays. Returns the clamped
    int seconds (RATE_LIMIT_BACKOFF_MIN_S..MAX_S; DEFAULT when the bucket
    matches but no hint parses), or None when the message is not a
    rate-limit refusal. Pure + clock-free: the caller owns the deadline.
    """
    if classify(message) != "rate_limit":
        return None
    m = RATE_LIMIT_RETRY_RE.search((message or "").lower())
    if m:
        return max(
            RATE_LIMIT_BACKOFF_MIN_S,
            min(RATE_LIMIT_BACKOFF_MAX_S, int(m.group(1))),
        )
    return RATE_LIMIT_BACKOFF_DEFAULT_S


class RelayQuiet:
    """Per-relay refusal state machine. All state is session-scoped (nothing
    persists to disk); ``reset()`` clears it (test hook + app restart)."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._badges = {}  # url -> set[str]
        self._rate_toast_ts = {}  # url -> monotonic of last surfaced toast
        # req-budget-v1 §6.2: subscription-path sub_limit surfacing throttle
        # (one event per relay per SUB_LIMIT_TOAST_WINDOW_S). Separate dict from
        # _rate_toast_ts so the publish-path and subscription-path windows never
        # consume each other (§6.3).
        self._sub_limit_ts = {}  # url -> monotonic of last surfaced sub_limit
        self._blocked_count = {}  # url -> int (cumulative this session)
        self._write_suspended = set()  # urls out of the write fan-out
        self._read_suspended = set()  # urls out of the read fan-out
        self._auth_toast_shown = set()  # urls whose auth toast already fired
        self._kind_excluded = {}  # url -> set[int] (session)
        self._suggested = set()  # urls whose write-removal suggestion fired

    # -- publish/OK path -----------------------------------------------------

    def record_publish_refusal(self, url, message, kind=None):
        """Feed one OK accepted=false. Updates badge/suspension/exclusion
        state and returns the action dict (also consumed by tests):

            {"bucket", "badge", "write_suspended", "suggest_remove_write",
             "excluded_kind"}
        """
        url = _norm(url)
        bucket = classify(message)
        action = {
            "bucket": bucket,
            "badge": None,
            "write_suspended": False,
            "suggest_remove_write": False,
            "excluded_kind": None,
        }
        if bucket == "duplicate":
            return action  # silent: no badge, no exclusion, no suspension
        if bucket == "blocked":
            self._add_badge(url, BADGE_BLOCKED)
            action["badge"] = BADGE_BLOCKED
            self._blocked_count[url] = self._blocked_count.get(url, 0) + 1
            if self._blocked_count[url] >= BLOCKED_SUSPEND_THRESHOLD:
                self._write_suspended.add(url)
                action["write_suspended"] = True
                if url not in self._suggested:
                    self._suggested.add(url)
                    action["suggest_remove_write"] = True
        elif bucket == "payment":
            self._add_badge(url, BADGE_PAYMENT)
            action["badge"] = BADGE_PAYMENT
        elif bucket == "auth":
            self._add_badge(url, BADGE_SIGNIN)
            action["badge"] = BADGE_SIGNIN
        elif bucket == "pow":
            # §5: PoW-needed relays leave the DEFAULT write fan-out; opting
            # back in is a user action (reenable).
            self._add_badge(url, BADGE_POW)
            self._write_suspended.add(url)
            action["badge"] = BADGE_POW
            action["write_suspended"] = True
        elif bucket == "not_allowed":
            # Surprise refusal for this kind: exclude the kind from this
            # relay for the session (next publish won't re-ask, so the toast
            # is naturally once per (relay, kind)).
            if kind is not None:
                self._kind_excluded.setdefault(url, set()).add(int(kind))
                action["excluded_kind"] = int(kind)
        return action

    def should_surface_publish_failure(self, url, message):
        """Gate for the aggregated publish-result (the visible failure).
        rate-limited: at most one toast per relay per 10 min window (the
        window is consumed here, at the surfacing point). Everything else —
        including duplicate's calm one-shot 'Already posted' card, which
        legible-failures-v1 pins — surfaces."""
        url = _norm(url)
        if classify(message) == "rate_limit":
            now = self._clock()
            last = self._rate_toast_ts.get(url)
            if last is not None and (now - last) < RATE_LIMIT_TOAST_WINDOW_S:
                return False
            self._rate_toast_ts[url] = now
        return True

    def record_publish_success(self, url):
        """An accepted OK proves the relay is working again: re-arm its rate
        toast window so a FUTURE rate-limit is worth mentioning again."""
        self._rate_toast_ts.pop(_norm(url), None)

    def should_surface_sub_limit(self, url):
        """req-budget-v1 §6.2: gate for a sub_limit surfacing (a 'too many
        concurrent REQs' NOTICE, a local budget drop, or a §4.3 parked event).
        At most one event per relay per SUB_LIMIT_TOAST_WINDOW_S; the window is
        consumed here, at the surfacing point. Returns True to surface."""
        url = _norm(url)
        now = self._clock()
        last = self._sub_limit_ts.get(url)
        if last is not None and (now - last) < SUB_LIMIT_TOAST_WINDOW_S:
            return False
        self._sub_limit_ts[url] = now
        return True

    # -- read path (NIP-42) ---------------------------------------------------

    def record_read_auth_failure(self, url, message=""):
        """A failed NIP-42 auth round: badge + skip reads for the session.
        Returns True only for the FIRST failure per relay per session — the
        caller surfaces exactly one toast, later refusals ride the badge."""
        url = _norm(url)
        self._add_badge(url, BADGE_SIGNIN)
        self._read_suspended.add(url)
        if url in self._auth_toast_shown:
            return False
        self._auth_toast_shown.add(url)
        return True

    def clear_read_skip(self, url):
        """AUTH succeeded (or the user re-enabled the relay): reads resume."""
        url = _norm(url)
        self._read_suspended.discard(url)
        self._auth_toast_shown.discard(url)

    # -- fan-out queries -------------------------------------------------------

    def write_suspended(self, url):
        return _norm(url) in self._write_suspended

    def read_suspended(self, url):
        return _norm(url) in self._read_suspended

    def kind_excluded(self, url, kind):
        return kind is not None and int(kind) in self._kind_excluded.get(
            _norm(url), set()
        )

    def suggested_write_removal(self, url):
        return _norm(url) in self._suggested

    def badges(self, url):
        """Row badges: live observations merged with cached NIP-11 flags
        (payment_required / auth_required / min_pow_difficulty). Cache-only —
        safe to call from the settings UI on every refresh."""
        url = _norm(url)
        out = set(self._badges.get(url, ()))
        try:
            from . import relay_sentinel

            cap = relay_sentinel.cached_capability(url)
        except Exception:
            cap = None
        if cap is not None:
            limits = getattr(cap, "limits", None) or {}
            observed = getattr(cap, "observed", None) or {}
            if limits.get("payment_required") or getattr(
                cap, "fees_admission_msats", None
            ):
                out.add(BADGE_PAYMENT)
            if limits.get("auth_required") or observed.get("auth_required_for"):
                out.add(BADGE_SIGNIN)
            if limits.get("min_pow_difficulty"):
                out.add(BADGE_POW)
        return [b for b in BADGE_ORDER if b in out]

    # -- user actions / lifecycle ------------------------------------------------

    def reenable(self, url):
        """The user re-enabled the relay (write role toggled on, or the entry
        unparked): lift the automatic suspensions and re-allow suggestions."""
        url = _norm(url)
        self._write_suspended.discard(url)
        self._read_suspended.discard(url)
        self._suggested.discard(url)
        self._blocked_count.pop(url, None)
        self._badges.pop(url, None)
        self._kind_excluded.pop(url, None)

    def reset(self):
        self._badges.clear()
        self._rate_toast_ts.clear()
        self._blocked_count.clear()
        self._write_suspended.clear()
        self._read_suspended.clear()
        self._auth_toast_shown.clear()
        self._kind_excluded.clear()
        self._suggested.clear()
        self._sub_limit_ts.clear()

    def _add_badge(self, url, badge):
        self._badges.setdefault(url, set()).add(badge)


# Session singleton — the client and the settings UI share one instance
# (same pattern as relay_sentinel's overlay: module functions wrap it).
QUIET = RelayQuiet()


def record_publish_refusal(url, message, kind=None):
    return QUIET.record_publish_refusal(url, message, kind)


def should_surface_publish_failure(url, message):
    return QUIET.should_surface_publish_failure(url, message)


def should_surface_sub_limit(url):
    return QUIET.should_surface_sub_limit(url)


def record_publish_success(url):
    QUIET.record_publish_success(url)


def record_read_auth_failure(url, message=""):
    return QUIET.record_read_auth_failure(url, message)


def clear_read_skip(url):
    QUIET.clear_read_skip(url)


def write_suspended(url):
    return QUIET.write_suspended(url)


def read_suspended(url):
    return QUIET.read_suspended(url)


def kind_excluded(url, kind):
    return QUIET.kind_excluded(url, kind)


def suggested_write_removal(url):
    return QUIET.suggested_write_removal(url)


def badges(url):
    return QUIET.badges(url)


def reenable(url):
    QUIET.reenable(url)


def reset_session_state():
    """Test hook: drop all refusal state (parity with relay_sentinel)."""
    QUIET.reset()
