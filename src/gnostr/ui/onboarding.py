"""Create-account wizard (Gitea #14 / docs/onboarding-key-management.md P1).

Flow: intro (generate) -> gate (un-skippable nsec type-back confirm) ->
wrap (optional NIP-49 password encryption of the backup) -> done (commit to
libsecret + login + bootstrap profile). Closing before 'done' discards the
key — nothing is persisted until the gate is passed and the wrap choice made.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango

from .. import nostr_utils, vocab
from ..key_manager import KeyManager


def gate_passed(expected_nsec, typed):
    """The gate rule: the user must reproduce the nsec exactly (modulo
    surrounding whitespace) before the wizard advances."""
    return typed.strip() == expected_nsec


def _page():
    box = Gtk.Box(
        orientation=Gtk.Orientation.VERTICAL,
        spacing=12,
        margin_top=24,
        margin_bottom=24,
        margin_start=24,
        margin_end=24,
    )
    return box


def _scrolled(box):
    """Pages with wrapped key blobs can exceed portrait height; make them scroll."""
    sw = Gtk.ScrolledWindow(vexpand=True)
    sw.set_child(box)
    return sw


class CreateAccountWindow(Adw.Window):
    def __init__(self, client, main_window):
        super().__init__()
        self.client = client
        self.main_window = main_window
        self._priv_hex = None
        self._nsec = None
        self._npub = None
        self.set_title("Create Account")
        self.set_default_size(420, 560)
        self.set_transient_for(main_window)
        self.set_modal(True)

        toolbar = Adw.ToolbarView()
        self.set_content(toolbar)
        toolbar.add_top_bar(Adw.HeaderBar())

        self.view_stack = Adw.ViewStack()
        toolbar.set_content(self.view_stack)
        self._build_intro()
        self._build_gate()
        self._build_wrap()
        self._build_mute()

    # ---- page: intro ----------------------------------------------------
    def _build_intro(self):
        page = _page()
        page.append(
            Gtk.Label(
                label=(
                    "A Nostr account is a secret key this device will create "
                    "for you.\n\nIf you lose this key, your account is gone "
                    "forever — there is no password reset."
                ),
                wrap=True,
                xalign=0,
            )
        )
        btn = Gtk.Button(
            label="Generate My Key", css_classes=["pill", "suggested-action"]
        )
        btn.set_halign(Gtk.Align.CENTER)
        btn.connect("clicked", self._on_generate)
        page.append(btn)
        self.view_stack.add_named(page, "intro")

    def _on_generate(self, btn):
        self._priv_hex, pub_hex = nostr_utils.generate_keypair()
        self._nsec = nostr_utils.hex_to_nsec(self._priv_hex)
        self._npub = nostr_utils.hex_to_npub(pub_hex)
        self._build_gate_widgets()
        self.view_stack.set_visible_child_name("gate")

    # ---- page: backup gate ----------------------------------------------
    def _build_gate(self):
        self._gate_box = _page()
        self.view_stack.add_named(_scrolled(self._gate_box), "gate")

    def _build_gate_widgets(self):
        self._gate_box.append(
            Gtk.Label(
                label="Write this down NOW. It is shown only once.", wrap=True, xalign=0
            )
        )
        self._nsec_label = Gtk.Label(
            label="•" * 24,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            selectable=True,
            css_classes=["monospace"],
            xalign=0,
        )
        self._gate_box.append(self._nsec_label)
        reveal = Gtk.Button(label="Reveal")
        reveal.connect("clicked", self._on_reveal)
        self._gate_box.append(reveal)
        self._gate_entry = Gtk.Entry(placeholder_text="Type your key back exactly")
        self._gate_entry.set_visibility(True)
        self._gate_box.append(self._gate_entry)
        self._gate_error = Gtk.Label(label="", css_classes=["error-label"])
        self._gate_box.append(self._gate_error)
        nxt = Gtk.Button(
            label="I saved it — continue",
            css_classes=["pill", "suggested-action"],
        )
        nxt.connect("clicked", self._on_gate_confirmed)
        self._gate_box.append(nxt)

    def _on_reveal(self, btn):
        self._nsec_label.set_text(self._nsec)

    def _on_gate_confirmed(self, btn):
        if not gate_passed(self._nsec, self._gate_entry.get_text()):
            self._gate_error.set_text(
                "Doesn't match. Check your written copy and try again."
            )
            return
        self.view_stack.set_visible_child_name("wrap")

    # ---- page: wrap (optional NIP-49) ------------------------------------
    def _build_wrap(self):
        page = _page()
        _wrap_lbl = Gtk.Label(
            label=vocab.text("onboarding_wrap_reco"),
            wrap=True,
            xalign=0,
        )
        vocab.attach(_wrap_lbl, "onboarding_wrap_reco")
        page.append(_wrap_lbl)
        # AdwPasswordEntryRow requires a GtkListBox parent (device warning
        # otherwise); the boxed-list class gives it the standard card look.
        pwbox = Gtk.ListBox(css_classes=["boxed-list"])
        pwbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self._pw1 = Adw.PasswordEntryRow(title="Backup password")
        self._pw2 = Adw.PasswordEntryRow(title="Repeat password")
        pwbox.append(self._pw1)
        pwbox.append(self._pw2)
        page.append(pwbox)
        self._wrap_error = Gtk.Label(label="", css_classes=["error-label"])
        page.append(self._wrap_error)
        encrypt_btn = Gtk.Button(
            label="Encrypt backup", css_classes=["pill", "suggested-action"]
        )
        encrypt_btn.connect("clicked", self._on_encrypt_backup)
        page.append(encrypt_btn)
        skip = Gtk.Button(
            label="Skip — my written copy is enough", css_classes=["flat"]
        )
        skip.connect("clicked", lambda b: self._goto_mute())
        page.append(skip)
        self._wrap_box = page
        self.view_stack.add_named(_scrolled(page), "wrap")

    # ---- page: mute (keyword-filter-v1 §6.2, last page before handoff) ----
    def _build_mute(self):
        """One SwitchRow per bundled preset, default OFF. Skip stores
        nothing except mute-wizard-seen (byte-for-byte pre-feature);
        enabling writes the local subscribed-set store only — never
        publishes (§6.3)."""
        from .. import keyword_presets as kp

        page = _page()
        page.append(
            Gtk.Label(
                label="Content filters",
                css_classes=["title-2"],
                wrap=True,
                xalign=0,
            )
        )
        page.append(
            Gtk.Label(
                label=(
                    "Optional word lists hide posts with sexual language "
                    "or hate slurs. Filters stay on this device — nothing "
                    "you choose here is published."
                ),
                wrap=True,
                xalign=0,
            )
        )
        self._mute_switches = {}
        presets = kp.load_presets()
        if presets:
            box = Gtk.ListBox(css_classes=["boxed-list"])
            box.set_selection_mode(Gtk.SelectionMode.NONE)
            for preset in presets:
                row = Adw.SwitchRow()
                row.set_title(str(preset.get("title") or preset.get("d") or ""))
                row.set_subtitle(
                    f"{preset.get('plain_language_desc', '')} "
                    f"({preset.get('word_count', 0)} words)"
                )
                row.set_active(False)
                box.append(row)
                self._mute_switches[str(preset.get("d"))] = (row, preset)
            page.append(box)
        self._mute_error = Gtk.Label(label="", css_classes=["error-label"])
        self._mute_error.set_visible(False)
        page.append(self._mute_error)
        apply_btn = Gtk.Button(
            label="Start with selected filters",
            css_classes=["pill", "suggested-action"],
        )
        apply_btn.connect("clicked", self._apply_mute_choices)
        page.append(apply_btn)
        skip = Gtk.Button(label="Skip", css_classes=["flat"])
        skip.connect("clicked", self._skip_mute)
        page.append(skip)
        # No usable presets (missing/corrupt bundled files) => no page at
        # all: _goto_mute falls straight through to _finish (pre-feature).
        self._mute_page = page if presets else None
        if presets:
            self.view_stack.add_named(_scrolled(page), "mute")

    def _goto_mute(self):
        """Route the wrap/blob terminal buttons through the mute page.
        A user who already answered (or an install with no usable presets)
        goes straight to _finish — the exact pre-feature path."""
        from .. import shield_settings as cs

        if self._mute_page is None or cs.shield_get("mute-wizard-seen"):
            self._finish()
            return
        self.view_stack.set_visible_child_name("mute")

    def _skip_mute(self, *_):
        """Skip = stores untouched except the seen flag (§6.3)."""
        from .. import shield_settings as cs

        cs.shield_set("mute-wizard-seen", True)
        self._finish()

    def _apply_mute_choices(self, *_):
        """Enable the checked presets locally, then hand off. A preset
        refused by the B4 word budget is reported inline but never blocks
        account creation."""
        from .. import keyword_presets as kp
        from .. import shield_settings as cs

        db = getattr(self.client, "db", None)
        refused = []
        if db is not None:
            for _d, (row, preset) in self._mute_switches.items():
                if not row.get_active():
                    continue
                ok, notice = kp.enable_preset(db, preset)
                if not ok:
                    refused.append(notice)
        if refused:
            self._mute_error.set_text(refused[0])
            self._mute_error.set_visible(True)
        if any(row.get_active() for row, _p in self._mute_switches.values()):
            # MainWindow's handler bumps mute_ver and rebinds the feed once
            # the wizard hands off (idle_add keeps emission off this stack).
            try:
                GLib.idle_add(self.client.emit, "mute-sets-updated", "")
            except Exception:
                pass
        cs.shield_set("mute-wizard-seen", True)
        self._finish()

    def _on_encrypt_backup(self, btn):
        p1 = self._pw1.get_text()
        if len(p1) < 8:
            self._wrap_error.set_text("Use at least 8 characters.")
            return
        if p1 != self._pw2.get_text():
            self._wrap_error.set_text("Passwords don't match.")
            return
        from ..nip49 import nip49_encrypt

        blob = nip49_encrypt(self._priv_hex, p1)
        self._show_blob_page(blob)

    def _show_blob_page(self, blob):
        page = _page()
        page.append(
            Gtk.Label(
                label=(
                    "Store this encrypted backup somewhere safe. You will "
                    "need the password to restore it."
                ),
                wrap=True,
                xalign=0,
            )
        )
        lbl = Gtk.Label(
            label=blob,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            selectable=True,
            css_classes=["monospace"],
            xalign=0,
        )
        page.append(lbl)
        copy = Gtk.Button(label="Copy to clipboard")
        copy.connect("clicked", lambda b: self._copy(blob))
        page.append(copy)
        done = Gtk.Button(
            label="I stored it — finish", css_classes=["pill", "suggested-action"]
        )
        done.connect("clicked", lambda b: self._goto_mute())
        page.append(done)
        self.view_stack.add_named(_scrolled(page), "blob")
        self.view_stack.set_visible_child_name("blob")

    def _copy(self, text):
        from gi.repository import Gdk

        display = Gdk.Display.get_default()
        if display:
            # Gdk.Clipboard has no set_text() in GTK4 — see dialogs.py
            # ExportKeyDialog.on_copy (issue #33).
            display.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(text))

    # ---- finish: commit to keyring + login + bootstrap -------------------
    def _finish(self):
        # multi-account-switching-v1 §E: new accounts live in their own
        # keyring slot; the registry row + current-account pointer are set
        # by perform_login -> client.set_keys.
        if not KeyManager.save_key_for(
            nostr_utils.get_public_key(self._priv_hex), self._priv_hex
        ):
            # Surface the failure but keep the user on the wrap page so the
            # generated key is not lost: they can retry after unlocking.
            self.view_stack.set_visible_child_name("wrap")
            page_box = self._wrap_box
            err = Gtk.Label(
                label=(
                    "Keyring save failed — key held in memory only. "
                    "Retry after unlocking the keyring."
                ),
                wrap=True,
                xalign=0,
                css_classes=["error-label"],
            )
            page_box.append(err)
            return
        self.main_window.perform_login(self._priv_hex)
        self.close()
        # Profile bootstrap: never land a new user on a blank identity.
        from ..dialogs import EditProfileDialog

        dlg = EditProfileDialog(self.client, self.main_window)
        dlg.present()

        # H1 (spec nipw-welcome-wizard-v1 §3.2): arm the welcome wizard —
        # MainWindow presents it when the profile dialog above closes
        # (the arm entry locates the dialog via the toplevel list itself).
        getattr(self.main_window, "arm_welcome", lambda: None)()

        def _surface_share_card(*_):
            # First launch after key creation: surface the share card once
            # (spec nipw-find-your-people-v1 §5.6) — right after the profile
            # dialog closes, so the card shows the fresh name/avatar.
            try:
                self.main_window.show_find_people()
            except Exception:
                pass

        dlg.connect("destroy", _surface_share_card)
