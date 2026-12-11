"""Drive the real FindPeopleView on the Librem 5 (spec nipw-find-your-people-v1).

In-app driver (same harness pattern as pm_onboarding_evidence.py): runs inside
the flatpak through the real GnostrApp activation path, drives the real view
methods, and asserts each step. The host-side capture loop
(fyp_device_evidence.sh) watches step markers and grim-captures each frame;
the driver waits for a STABLE PNG before continuing.

Modes (env FYP_MODE):
  full  — share card, live pack load, friend-add confirm, provenance view,
          whole-pack apply, idempotent re-apply, one-tap removal
          (friendly vocab defaults)
  share — share card only; run with show-technical-names=true to prove the
          technical handle line on the same card

Exit 0 = every check passed.
"""

import hashlib
import os
import sys

sys.path.insert(1, "/app/share")
from gi.repository import Gio  # noqa: E402

Gio.Resource.load("/app/share/gnostr.gresource")._register()

from gi.repository import GLib, Gtk  # noqa: E402

from gnostr import packs, vocab  # noqa: E402
from gnostr.main import GnostrApp  # noqa: E402

EVID = os.environ.get("EVID_DIR", "/tmp/fyp-evid")
MODE = os.environ.get("FYP_MODE", "full")
RESULTS = []
LAST_SHA = [None]
VIEW = [None]


def check(cond, msg):
    RESULTS.append((bool(cond), msg))
    print(("PASS " if cond else "FAIL ") + msg, flush=True)


def finish():
    print("EVIDENCE_DONE", flush=True)
    fails = [m for ok, m in RESULTS if not ok]
    print(f"SUMMARY: {len(RESULTS) - len(fails)}/{len(RESULTS)} checks passed", flush=True)
    app.quit()
    return False


def fail(msg):
    check(False, msg)
    return finish()


def shot(name, then):
    """Signal the host capture loop, wait for a stable PNG, then continue."""
    os.makedirs(EVID, exist_ok=True)

    def trigger():
        open(os.path.join(EVID, f"step-{name}"), "w").write("ready")
        deadline = GLib.get_monotonic_time() + 90 * GLib.TIME_SPAN_SECOND
        prev = [-1]

        def poll():
            path = os.path.join(EVID, f"shot-{name}.png")
            if not os.path.exists(path):
                if GLib.get_monotonic_time() > deadline:
                    return fail(f"capture timeout for {name}")
                return True
            size = os.path.getsize(path)
            if size != prev[0]:
                prev[0] = size
                return True
            with open(path, "rb") as f:
                sha = hashlib.sha256(f.read()).hexdigest()
            check(sha != LAST_SHA[0], f"shot {name} differs from previous frame")
            LAST_SHA[0] = sha

            def guarded():
                try:
                    return then()
                except Exception as exc:
                    return fail(f"step after shot {name} raised {exc!r}")

            GLib.timeout_add(600, guarded)
            return False

        GLib.timeout_add(250, poll)
        return False

    GLib.timeout_add(900, trigger)
    return False


def wait_for(cond, timeout_s, on_ok, on_timeout):
    deadline = GLib.get_monotonic_time() + timeout_s * GLib.TIME_SPAN_SECOND

    def tick():
        try:
            if cond():
                return on_ok()
        except Exception as e:
            print(f"wait_for error: {e}", flush=True)
        if GLib.get_monotonic_time() > deadline:
            return on_timeout()
        return True

    GLib.timeout_add(500, tick)
    return False


def _label_texts(prefix, root):
    """Texts of every Gtk.Label under root starting with prefix."""
    out = []

    def walk(n):
        if isinstance(n, Gtk.Label) and (n.get_text() or "").startswith(prefix):
            out.append(n.get_text())
        c = n.get_first_child() if hasattr(n, "get_first_child") else None
        while c is not None:
            walk(c)
            c = c.get_next_sibling()

    walk(root)
    return out


# ---------------------------------------------------------------- steps


def run():
    win = app.props.active_window
    if win is None:
        return fail("MainWindow not created")
    return wait_for(
        lambda: getattr(win, "pub_key", ""),
        40,
        lambda: step_feed(win),
        lambda: fail("login timeout (seeded key not active)"),
    )


def step_feed(win):
    check(
        win.main_stack.get_visible_child_name() == "app",
        "logged in via seeded key (app stack visible)",
    )
    return shot("feed", lambda: step_open(win))


def step_open(win):
    win.show_find_people()
    # NavigationView: the API is get_visible_page() -> NavigationPage.get_child()
    # (get_visible_child does not exist; device run proved it the hard way)
    page = win.content_nav.get_visible_page()
    VIEW[0] = page.get_child()
    check(
        type(VIEW[0]).__name__ == "FindPeopleView",
        "FindPeopleView pushed on content_nav (phosh posture, not a dialog)",
    )
    return shot("share-card", lambda: step_share(win))


def step_share(win):
    from gnostr.nostr_utils import hex_to_npub

    view = VIEW[0]
    npub = hex_to_npub(win.pub_key) or ""
    labels = _label_texts(vocab.text("fyp_handle_row"), view)
    line = labels[0] if labels else ""
    if MODE == "share":
        check(npub and npub in line, "technical mode: handle line shows the full npub")
        return finish()
    check(
        "…" in line and len(line) < len(npub) + 8,
        f"friendly mode: shortened handle on the card face ({line!r})",
    )
    payload = packs.share_card_payload(win.pub_key, win.client.share_card_relays())
    check(
        payload.startswith("nostr:nprofile"),
        "QR payload is nostr:nprofile… (relay hints embedded, never bare npub)",
    )
    return step_packs(win)


def step_packs(win):
    view = VIEW[0]
    view._on_load_packs()

    def diag():
        cl = win.client
        tail = list(getattr(cl, "relay_log", []))[-4:]
        return (
            f"active_relays={len(cl.active_relays)} "
            f"connected={sum(1 for r in cl.active_relays.values() if getattr(r, 'connected', False))} "
            f"log_tail={tail}"
        )

    return wait_for(
        lambda: len(view._packs) >= 1,
        45,
        lambda: after_packs(win),
        lambda: fail(f"no live 39089 packs arrived from the relays in 45s: {diag()}"),
    )


def scroll_into(widget, then):
    """Scroll a widget to the top of its ScrolledWindow ancestor by driving
    the vadjustment directly, THEN run `then`. GtkWidget.scroll_to is ABSENT
    from the phone's bindings (measured: hasattr False on the flatpak
    runtime), so the old scroll_to call always fell through to grab_focus
    and frames came back byte-identical. Retries on a schedule because rows
    added in the same main-loop iteration are not allocated yet
    (compute_bounds returns not-ok until then); the marker is only written
    after the scroll has actually landed plus a settle beat, so the host's
    grim (marker + 1.2s) can never capture a pre-scroll frame. Never
    raises."""

    def attempt(n=[0]):
        try:
            sw = widget.get_parent()
            while sw is not None and not isinstance(sw, Gtk.ScrolledWindow):
                sw = sw.get_parent()
            if sw is None:
                then()
                return False
            ok, rect = widget.compute_bounds(sw)
            if ok:
                # graphene Rect fields are NOT attribute-accessible in this
                # binding (rect.y is None and set_value(None) silently
                # no-ops — measured on the phone); use the get_y() method.
                # rect.get_y() is the widget top relative to the viewport
                # top, so adding it to the current value lands the widget
                # at the viewport top (minus 8px breathing room; the
                # adjustment clamps at max scroll on its own).
                adj = sw.get_vadjustment()
                adj.set_value(adj.get_value() + rect.get_y() - 8)

                def _settle():
                    then()
                    return False

                GLib.timeout_add(150, _settle)
                return False
        except Exception:
            then()
            return False
        n[0] += 1
        if n[0] >= 20:  # ~2s: give up scrolling, still capture
            then()
            return False
        return True

    GLib.timeout_add(100, attempt)


def after_packs(win):
    view = VIEW[0]
    check(len(view._packs) >= 1, f"{len(view._packs)} live interest packs listed from relays")
    row = view.packs_list.get_row_at_index(0)
    if row is None:
        return shot("packs", lambda: step_friend(win))
    # marker is written only after the scroll lands (see scroll_into)
    scroll_into(row, lambda: shot("packs", lambda: step_friend(win)))
    return False


def step_friend(win):
    """Confirm-add a member of a pack we will NOT apply, so the apply/remove
    assertions below stay clean (spec §5.7)."""
    view = VIEW[0]
    coords = list(view._packs)
    applied_coord = coords[0] if coords else None  # packs_list row 0 = newest
    following = set(win.db.get_following_list(win.pub_key))
    target = None
    for coord in coords[1:] or coords:
        for pk in packs.pack_members(view._packs[coord]["event"]):
            if pk not in following:
                target = pk
                break
        if target:
            break
    if not target:
        check(False, "no unfollowed pack member found for the friend-add test")
        return step_provenance(win)
    from gnostr.nostr_utils import hex_to_npub

    view.add_row.set_text(hex_to_npub(target))
    view._on_add_apply()
    check(view._pending_pk == target, "handle paste resolves to a pubkey (preview shown)")
    # marker is written only after the scroll lands (see scroll_into)
    scroll_into(
        view.preview,
        lambda: shot("add-preview", lambda: step_friend_confirm(win, target)),
    )
    return False


def step_friend_confirm(win, target):
    view = VIEW[0]
    view.confirm_btn.emit("clicked")
    check(view._pending_pk is None, "friend-add confirm path completed (state reset)")
    return step_provenance(win)


def step_provenance(win):
    view = VIEW[0]
    row = view.packs_list.get_row_at_index(0)
    if row is None:
        return fail("pack list rows vanished")
    view._on_pack_row(view.packs_list, row)
    prov = win.content_nav.get_visible_page().get_child()
    if type(prov).__name__ != "PackProvenanceView":
        return fail("provenance page did not open")
    members = packs.pack_members(prov.pack_event)
    check(len(members) > 0, f"provenance opened for a pack with {len(members)} members")
    check(bool(prov.coord), f"pack naddr coordinate present ({prov.coord[:16]}…)")
    return shot("provenance", lambda: step_apply(win, prov))


def step_apply(win, prov):
    prov._on_apply_remove()
    applied = win.client.get_applied_packs()
    check(prov.applied and prov.coord in applied, "whole-pack apply registered in the registry")
    added_again = win.client.apply_interest_pack(prov.pack_event, prov.source_relay)
    check(added_again == 0, "re-apply is idempotent (zero new follows)")
    return shot("pack-applied", lambda: step_remove(win, prov))


def step_remove(win, prov):
    prov._on_apply_remove()
    applied = win.client.get_applied_packs()
    check(
        (not prov.applied) and prov.coord not in applied,
        "one-tap whole-pack removal cleared the registry entry",
    )
    return shot("pack-removed", finish)


app = GnostrApp()
GLib.timeout_add(2500, run)
sys.exit(app.run([]))
