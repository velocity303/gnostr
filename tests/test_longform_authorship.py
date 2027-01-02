"""Longform authorship tier-1 tests (My Posts / profile Articles / Tracked).

Mirrors the harnesses it reuses:
- client fan-in: FakeLongformClient + _bound from test_longform.py (real
  NostrClient methods ast-extracted and attached as CLASS attributes so the
  descriptor rule binds self — instance attributes lose a positional arg);
- UI wiring: _class_method ast-extraction from test_longform_ui.py (the gi
  Mock base classes make the real widget classes unusable at tier-1).

Covers: filter shapes, sub-id stability, fetch_articles_by_author /
fetch_articles_tracked fan-in settle (REQ shape, client-side author match,
duplicate capture, dedupe/newest-first, concurrent join, empty-input
short-circuits), and the Tracked add-entry npub/hex decode path.
"""

from test_longform import A_PUB, B_PUB, FakeLongformClient, _bound, _CLIENT_PATH
from test_longform_ui import _ARTICLES, _class_method

from gnostr import longform, nostr_utils

C_PUB = "c" * 64


def _mk_article(pk, d, created_at, title=None):
    ev = {
        "pubkey": pk,
        "kind": longform.KIND_ARTICLE,
        "created_at": created_at,
        "tags": [["d", d]] + ([["title", title]] if title else []),
        "content": f"body of {d}",
    }
    ev["id"] = nostr_utils.compute_event_id(ev)
    return ev


class AuthorshipClient(FakeLongformClient):
    """Fake self + the two new real fetch methods, same _bound contract."""

    fetch_articles_by_author = _bound("fetch_articles_by_author")
    fetch_articles_tracked = _bound("fetch_articles_tracked")
    _handle_longform_closed = _bound("_handle_longform_closed")


# --- data layer: filter shapes -------------------------------------------------


class TestFilters:
    def test_author_filter_shape(self):
        f = longform.author_articles_filter(A_PUB)
        assert f == {
            "kinds": [30023],
            "authors": [A_PUB],
            "limit": longform.ARTICLE_FEED_LIMIT,
        }
        assert longform.author_articles_filter(A_PUB, 5)["limit"] == 5

    def test_tracked_filter_shape_and_copy(self):
        pks = [A_PUB, B_PUB]
        f = longform.tracked_articles_filter(pks, limit=7)
        assert f == {"kinds": [30023], "authors": [A_PUB, B_PUB], "limit": 7}
        # the filter must not alias the caller's list
        pks.append(C_PUB)
        assert f["authors"] == [A_PUB, B_PUB]


# --- data layer: sub ids --------------------------------------------------------


class TestSubIds:
    def test_author_sub_id_stable_and_scoped(self):
        s1 = longform.author_articles_sub_id(A_PUB)
        assert s1 == longform.author_articles_sub_id(A_PUB)
        assert s1 != longform.author_articles_sub_id(B_PUB)
        assert s1.startswith("longform_")
        assert len(s1) <= 64  # NIP-01 sub_id cap

    def test_tracked_sub_id_stable(self):
        assert longform.tracked_articles_sub_id() == \
            longform.tracked_articles_sub_id()
        assert longform.tracked_articles_sub_id().startswith("longform_")


# --- client: fetch_articles_by_author -------------------------------------------


class TestFetchByAuthor:
    def _fetch(self, c, pk=A_PUB):
        calls = []
        c.fetch_articles_by_author(pk, lambda cards, meta: calls.append((cards, meta)))
        return calls

    def test_req_shape_per_read_relay(self):
        c = AuthorshipClient()
        self._fetch(c)
        sub_id = longform.author_articles_sub_id(A_PUB)
        reqs = c.reqs_for(sub_id)
        assert len(reqs) == 2  # one per read relay
        assert all(f == longform.author_articles_filter(A_PUB, 100)
                   for f in reqs)

    def test_capture_matches_author_only_and_dedupes(self):
        c = AuthorshipClient()
        calls = self._fetch(c)
        sub_id = longform.author_articles_sub_id(A_PUB)
        art = _mk_article(A_PUB, "x", 100)
        c._longform_note(art, "wss://r0.example")
        c._longform_note(art, "wss://r1.example")  # multi-relay duplicate
        c._longform_note(_mk_article(B_PUB, "z", 120), "wss://r0.example")
        st = c._longform_fetches[sub_id]
        assert len(st["events"]) == 1  # author match only, captured once

    def test_settle_parses_dedupes_newest_first(self):
        c = AuthorshipClient()
        calls = self._fetch(c)
        sub_id = longform.author_articles_sub_id(A_PUB)
        old = _mk_article(A_PUB, "x", 100, title="x v1")
        new = _mk_article(A_PUB, "x", 200, title="x v2")  # same (pk,d) edit
        other = _mk_article(A_PUB, "y", 150, title="y")
        junk = {"pubkey": A_PUB, "kind": 30023, "created_at": 300,
                "tags": [], "content": "no d-tag"}  # not addressable
        for ev in (old, new, other, junk):
            c._longform_note(ev, "wss://r0.example")
        c.eose_all(sub_id)
        assert len(calls) == 1
        cards, meta = calls[0]
        assert meta == {"fallback_used": False}
        assert all(isinstance(x, longform.ArticleCard) for x in cards)
        # newest edit wins per (pubkey, d); output newest-first
        assert [x.d for x in cards] == ["x", "y"]
        assert cards[0].title == "x v2"

    def test_concurrent_fetch_joins_without_second_req(self):
        c = AuthorshipClient()
        calls1 = self._fetch(c)
        calls2 = self._fetch(c)  # in-flight -> joins
        assert len(c.all_reqs()) == 2  # still one REQ per relay
        c.eose_all(longform.author_articles_sub_id(A_PUB))
        assert len(calls1) == 1 and len(calls2) == 1

    def test_empty_pubkey_settles_immediately_no_req(self):
        c = AuthorshipClient()
        calls = self._fetch(c, pk="")
        assert calls == [([], {"settled_by": "no-key"})]
        assert c.all_reqs() == []

    def test_no_relays_settles_empty(self):
        c = AuthorshipClient(n_relays=0)
        calls = self._fetch(c)
        assert calls == [([], {"fallback_used": False})]

    def test_30023_ignored_when_no_fetch_in_flight(self):
        c = AuthorshipClient()
        c._longform_note(_mk_article(A_PUB, "x", 100), "wss://r0.example")
        assert c._longform_fetches == {}


# --- client: fetch_articles_tracked ----------------------------------------------


class TestFetchTracked:
    def _fetch(self, c, pks):
        calls = []
        c.fetch_articles_tracked(pks, lambda cards, meta: calls.append((cards, meta)))
        return calls

    def test_empty_list_settles_immediately_no_req(self):
        c = AuthorshipClient()
        assert self._fetch(c, []) == [([], {"settled_by": "no-authors"})]
        assert self._fetch(c, None) == [([], {"settled_by": "no-authors"})]
        assert c.all_reqs() == []

    def test_req_authors_list_deduped_lowercased(self):
        c = AuthorshipClient()
        self._fetch(c, [A_PUB, B_PUB, A_PUB.upper(), " "])
        sub_id = longform.tracked_articles_sub_id()
        reqs = c.reqs_for(sub_id)
        assert len(reqs) == 2
        assert all(f["authors"] == [A_PUB, B_PUB] for f in reqs)
        assert all(f["kinds"] == [30023] for f in reqs)

    def test_capture_matches_any_tracked_author(self):
        c = AuthorshipClient()
        calls = self._fetch(c, [A_PUB, B_PUB])
        sub_id = longform.tracked_articles_sub_id()
        c._longform_note(_mk_article(A_PUB, "a", 100), "wss://r0.example")
        c._longform_note(_mk_article(B_PUB, "b", 110), "wss://r0.example")
        c._longform_note(_mk_article(C_PUB, "c", 120), "wss://r0.example")
        c.eose_all(sub_id)
        cards, meta = calls[0]
        assert meta == {"fallback_used": False}
        assert sorted(x.pubkey for x in cards) == sorted([A_PUB, B_PUB])

    def test_merged_feed_dedupes_newest_first(self):
        c = AuthorshipClient()
        calls = self._fetch(c, [A_PUB, B_PUB])
        sub_id = longform.tracked_articles_sub_id()
        a_old = _mk_article(A_PUB, "x", 100)
        a_new = _mk_article(A_PUB, "x", 300)  # same (pk,d) edit
        b_mid = _mk_article(B_PUB, "y", 200)
        for ev in (a_old, b_mid, a_new):
            c._longform_note(ev, "wss://r0.example")
        c.eose_all(sub_id)
        cards, _ = calls[0]
        assert [(x.pubkey, x.d) for x in cards] == \
            [(A_PUB, "x"), (B_PUB, "y")]  # newest first, edit collapsed

    def test_concurrent_fetch_joins_without_second_req(self):
        c = AuthorshipClient()
        calls1 = self._fetch(c, [A_PUB])
        calls2 = self._fetch(c, [A_PUB])
        assert len(c.all_reqs()) == 2
        c.eose_all(longform.tracked_articles_sub_id())
        assert len(calls1) == 1 and len(calls2) == 1


# --- UI: Tracked add-entry decode path (tier-1 ast extraction) --------------------


_parse_author_input = _class_method(
    _ARTICLES, "AuthorArticlesPage", "_parse_author_input",
    extra_ns={"nostr_utils": nostr_utils},
)


class TestParseAuthorInput:
    def test_hex_passthrough_and_lowercase(self):
        assert _parse_author_input(A_PUB) == A_PUB
        assert _parse_author_input("  " + A_PUB.upper() + " ") == A_PUB

    def test_npub_decodes_via_app_helper(self):
        npub = nostr_utils.hex_to_npub(A_PUB)
        assert npub and _parse_author_input(npub) == A_PUB

    def test_garbage_rejected(self):
        assert _parse_author_input("") is None
        assert _parse_author_input("not-a-key") is None
        assert _parse_author_input("npub1invalid") is None
        assert _parse_author_input("deadbeef") is None  # short hex


class TestFanInConnectedCount:
    """longform-fanin-fix: EOSE fan-in counts only connected relays, a CLOSED
    counts as that relay's terminal answer, and the page deadline stays above
    the client backstop. Live miss 2026-12-31: one dead read relay (or one
    still connecting after an account switch) forced EVERY author/tracked
    fetch to the 12 s timeout, the page raced it at 14 s, and the late result
    was dropped — empty Articles / My Posts lists with no logged error."""

    def _fetch(self, c, pk=A_PUB):
        calls = []
        c.fetch_articles_by_author(pk, lambda cards, meta: calls.append((cards, meta)))
        return calls

    def test_disconnected_relay_excluded_from_fanin(self):
        c = AuthorshipClient()
        c.active_relays["wss://r0.example"].is_connected = True
        c.active_relays["wss://r1.example"].is_connected = False
        calls = self._fetch(c)
        sub_id = longform.author_articles_sub_id(A_PUB)
        assert c._longform_fetches[sub_id]["relay_count"] == 1
        c._longform_eose(sub_id, "wss://r0.example")
        assert len(calls) == 1  # settled without waiting for the dead relay

    def test_no_flag_falls_back_to_full_count(self):
        # ast fakes carry no is_connected attribute: the old full-set
        # semantics must survive unchanged.
        c = AuthorshipClient()
        calls = self._fetch(c)
        sub_id = longform.author_articles_sub_id(A_PUB)
        assert c._longform_fetches[sub_id]["relay_count"] == 2
        c._longform_eose(sub_id, "wss://r0.example")
        assert calls == []
        c._longform_eose(sub_id, "wss://r1.example")
        assert len(calls) == 1

    def test_closed_counts_as_fanin_answer(self):
        c = AuthorshipClient()
        calls = self._fetch(c)
        sub_id = longform.author_articles_sub_id(A_PUB)
        c._handle_longform_closed(sub_id, "wss://r0.example")
        assert calls == []
        c._handle_longform_closed(sub_id, "wss://r1.example")
        assert len(calls) == 1

    def test_closed_for_unknown_sub_is_noop(self):
        c = AuthorshipClient()
        self._fetch(c)
        c._handle_longform_closed("unrelated-sub", "wss://r0.example")

    def test_page_deadline_exceeds_client_backstop(self):
        import ast

        def _const(path, name):
            tree = ast.parse(open(path).read())
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    for t in node.targets:
                        if isinstance(t, ast.Name) and t.id == name:
                            return ast.literal_eval(node.value)
            raise AssertionError(f"{name} not found in {path}")

        client_ms = _const(_CLIENT_PATH, "LONGFORM_FETCH_TIMEOUT_MS")
        page_ms = _const(_ARTICLES, "AUTHOR_FETCH_DEADLINE_MS")
        assert page_ms > client_ms


def test_drain_quiet_window_wired():
    """longform-fanin-fix source guard: the settle drain must hold until the
    capture stream goes quiet (400 ms), not just until _verify_pending hits
    0 — cold relays EOSE while slow events are still in flight and the late
    frames were dropped post-settle."""
    import ast

    src = open(_CLIENT_PATH).read()
    tree = ast.parse(src)
    note = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_longform_note"
    )
    drain = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_longform_settle_drained"
    )
    assert "last_note_ms" in ast.dump(note)
    assert "last_note_ms" in ast.dump(drain)


def test_author_articles_page_stays_chrome_less():
    """ART-DOUBLE-CHROME source guard (CI tier).

    AuthorArticlesPage used to embed a bare Gtk.HeaderBar as its first child.
    nav.page_has_chrome only recognizes an AdwToolbarView, so the view was
    reported chrome-less and make_nav_page wrapped it in a SECOND
    AdwToolbarView + AdwHeaderBar: two stacked headers, duplicate window
    controls, and the inner bar fell back to the app name as its title.

    The page must stay chrome-less (NAV-BACKBUTTON / DM-2): _push_page owns
    exactly one header + the automatic back. This guard keeps CI green-meaningful
    because the real-GTK harness (test_longform_gtk_real.py) is meson-only and
    never runs in the pytest job.
    """
    import ast

    tree = ast.parse(open(_ARTICLES).read())
    cls = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.ClassDef) and n.name == "AuthorArticlesPage"
    )
    # No header chrome may be constructed anywhere in the class.
    for node in ast.walk(cls):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in ("HeaderBar", "ToolbarView"), (
                "AuthorArticlesPage constructs a "
                f"{node.func.attr} — the page must stay chrome-less so "
                "_push_page provides exactly one header (ART-DOUBLE-CHROME)"
            )
    # The refresh toolbar must survive: a plain Gtk.Box whose button drives
    # _fetch on "clicked" (tooltip + connection preserved by the fix).
    init = next(
        n for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "__init__"
    )
    dumped = ast.dump(init)
    assert "Box" in dumped, "refresh toolbar (Gtk.Box) missing"
    assert "view-refresh-symbolic" in dumped, "refresh button missing"
    clicked_handlers = [
        node
        for node in ast.walk(init)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "connect"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "clicked"
    ]
    assert clicked_handlers, "no clicked handler on the refresh button"
    assert any("_fetch" in ast.dump(h) for h in clicked_handlers), (
        "refresh clicked handler no longer drives _fetch"
    )
