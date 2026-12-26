"""Event inspector dialog (GNOSTR-EVI "Explain this event").

Shows the local verdict from event_explain.explain_event(): a plain-language
sentence first (failure-copy doctrine), the vocab-decoded kind, and a
Details expander with the per-check lines (recomputed id, signature check,
tag summary) plus the raw event JSON behind it. Pure local compute — this
module never touches the network; everything it renders was recomputed from
the stored event before the dialog opened.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from .. import vocab
from ..event_explain import VERDICT_OK, explain_event
from .peer_actions import copy_to_clipboard


class EventExplainDialog(Adw.Dialog):
    """Per-post inspector: 'is this event intact, and what is it?'"""

    def __init__(self, parent, event):
        super().__init__()
        self._parent = parent
        info = explain_event(event)

        self.set_title(vocab.text("explain_event_title"))
        self.set_content_width(360)
        self.set_content_height(360)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        self.set_child(toolbar)
        clamp = Adw.Clamp(maximum_size=360)
        toolbar.set_content(clamp)

        outer = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        clamp.set_child(outer)

        verdict = Gtk.Label(label=info["sentence"])
        verdict.set_wrap(True)
        verdict.set_xalign(0)
        verdict.add_css_class("heading")
        if info["verdict"] != VERDICT_OK:
            verdict.add_css_class("error-label")
        outer.append(verdict)

        kind = Gtk.Label(label=info["kind_label"])
        kind.set_xalign(0)
        kind.add_css_class("caption")
        kind.add_css_class("dim-label")
        outer.append(kind)

        # Signer row: profile name when the local store knows one, npub kept
        # parenthetical in friendly mode (vocabulary doctrine: npub is a
        # technical token, shown only as detail).
        npub_short = ""
        if info["npub"]:
            npub_short = info["npub"][:12] + "…" + info["npub"][-5:]
        name = None
        db = getattr(self._parent, "db", None)
        if db is not None and event.get("pubkey"):
            try:
                prof = db.get_profile(event["pubkey"])
            except Exception:
                prof = None
            if prof:
                name = prof.get("display_name") or prof.get("name") or None
        if name and vocab.friendly_mode():
            signer_text = f"From {name} ({npub_short})"
        elif name:
            signer_text = f"From {name} · {npub_short}"
        elif npub_short:
            signer_text = f"From {npub_short}"
        else:
            signer_text = "From an unknown author"
        signer = Gtk.Label(label=signer_text)
        signer.set_xalign(0)
        signer.set_wrap(True)
        signer.add_css_class("caption")
        outer.append(signer)

        if info["created_at_local"]:
            when = Gtk.Label(label=f"Posted {info['created_at_local']}")
            when.set_xalign(0)
            when.add_css_class("caption")
            when.add_css_class("dim-label")
            outer.append(when)

        expander = Gtk.Expander(label="Details")
        expander.set_margin_top(6)
        details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        expander.set_child(details)
        outer.append(expander)

        id_line = "Event id — recomputed with SHA-256: " + (
            "matches" if info["id_ok"] else "differs"
        )
        sig_line = "Author signature (BIP-340): " + (
            "valid" if info["sig_ok"] else "invalid"
        )
        for line in (id_line, sig_line, f"Tags: {info['tag_summary']}"):
            lbl = Gtk.Label(label=line)
            lbl.set_xalign(0)
            lbl.set_wrap(True)
            lbl.add_css_class("caption")
            details.append(lbl)
        for label, target in info["tag_decoded"]:
            lbl = Gtk.Label(label=f"{label} → {target}" if target else label)
            lbl.set_xalign(0)
            lbl.set_wrap(True)
            lbl.add_css_class("caption")
            lbl.add_css_class("dim-label")
            details.append(lbl)

        raw = Gtk.Label(label=info["raw_json"])
        raw.set_selectable(True)
        raw.set_xalign(0)
        raw.set_yalign(0)
        raw.add_css_class("monospace")
        raw.add_css_class("caption")
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroller.set_max_content_height(220)
        scroller.set_propagate_natural_height(True)
        scroller.set_child(raw)
        details.append(scroller)

        copy_btn = Gtk.Button(label=vocab.text("copy_event_json_item"))
        copy_btn.add_css_class("flat")
        copy_btn.set_size_request(-1, 44)
        copy_btn.connect("clicked", self._on_copy, info["raw_json"])
        outer.append(copy_btn)

    def _on_copy(self, _btn, payload):
        # GTK3's Gtk.Clipboard does not exist under GTK4 (AttributeError,
        # swallowed by the signal handler - the button silently did nothing).
        # House idiom: Gdk.ContentProvider via peer_actions (issue #33).
        copy_to_clipboard(self._parent, payload, "Copied post")
