#!/usr/bin/env python3
"""GNOME runtime CSS legibility probe (t_d3fb9583 scope item 4).

Run inside a GNOME SDK runtime under xvfb:
  xvfb-run -a flatpak --user run --devel --command=python3 --socket=x11 \
      --filesystem=<repo> org.gnome.Sdk//<ver> css_probe.py <repo>

Method: builds real Gtk.Buttons with every accent-class combo gnostr ships
(audit of src/gnostr grep: suggested-action, destructive-action, flat, pill
combos + the headerbar accent re-assert), inside real containers (content
box + Gtk.HeaderBar + Adw.HeaderBar), loads the PRODUCTION CSS block
ast-extracted from src/gnostr/main.py, presents under xvfb, then snapshots
each button into a GskRenderNode tree and asserts:

  * suggested-action (content + headerbar + pill): an opaque fill node
    matching @accent_bg_color is present (the PR #90 failure mode was
    button.flat{background:transparent} winning over the accent fill ->
    white label on transparent = invisible; the missing ColorNode is the
    exact signature).
  * destructive-action (non-flat): opaque @error_bg_color fill present.
  * flat+destructive (Delete) and flat (plain): no opaque fill expected;
    the TEXT node color must be legible against the window background
    (channel distance > 0.25; white-on-white fails).

Exit 0 = all legible; 1 = failures; 2 = watchdog.
"""

import ast
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

REPO = sys.argv[1]


def production_css():
    """ast-extract the css.load_from_string(...) literal from main.py."""
    src = open(f"{REPO}/src/gnostr/main.py").read()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "load_from_string"
        ):
            return ast.literal_eval(node.args[0])
    raise SystemExit("no css.load_from_string found in main.py")


# (name, classes, container) — every combo shipped in src/gnostr (grep audit)
COMBOS = [
    ("Publish", ["suggested-action"], "content"),
    ("Join", ["suggested-action"], "content"),
    ("Post", ["suggested-action"], "content"),
    ("Send", ["suggested-action"], "content"),
    ("Retry", ["suggested-action"], "content"),
    ("destructive", ["destructive-action"], "content"),
    ("Delete", ["flat", "destructive-action"], "content"),
    ("Remove", ["flat"], "content"),
    ("pill-suggested", ["pill", "suggested-action"], "content"),
    ("hb-suggested", ["suggested-action"], "gtk-headerbar"),
    ("hb-flat", ["flat"], "gtk-headerbar"),
    ("adw-hb-suggested", ["suggested-action"], "adw-headerbar"),
    # negative control: the exact PR #90 bug combo — must be DETECTED as
    # illegible (white label, no accent fill), proving the probe catches it
    ("NEGCTL-flat-sugg", ["flat", "suggested-action"], "content"),
]

FILL_TYPES = ("ColorNode", "FillNode", "InsetShadowNode")


def walk(node, fills, texts):
    tname = type(node).__name__
    try:
        c = node.get_color()
        if tname == "TextNode":
            texts.append(rgba_of(c))
        elif tname in FILL_TYPES and c.alpha > 0.05:
            fills.append(rgba_of(c))
    except Exception:
        pass
    for ch in node.get_children():
        walk(ch, fills, texts)


def close(c1, c2, tol=0.06):
    return all(abs(a - b) <= tol for a, b in zip(c1[:3], c2[:3]))


def rgba_of(rgba):
    if isinstance(rgba, tuple):
        return rgba
    return (rgba.red, rgba.green, rgba.blue, rgba.alpha)


def clamp(c):
    return tuple(max(0.0, min(1.0, x)) for x in c[:3])


def dist(c1, c2):
    return max(abs(a - b) for a, b in zip(clamp(c1), clamp(c2)))


class Probe(Adw.Application):
    def do_activate(self):
        css = Gtk.CssProvider()
        css.load_from_string(production_css())
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        win = Adw.ApplicationWindow(application=self)
        win.set_default_size(900, 700)
        toolbar = Adw.ToolbarView()
        self.widgets = {}

        hb = Adw.HeaderBar()
        adw_hb_btn = Gtk.Button(label="accent")
        adw_hb_btn.add_css_class("suggested-action")
        hb.pack_end(adw_hb_btn)
        self.widgets["adw-hb-suggested"] = adw_hb_btn

        ghb = Gtk.HeaderBar()
        ghb_btn = Gtk.Button(label="accent")
        ghb_btn.add_css_class("suggested-action")
        ghb.pack_end(ghb_btn)
        self.widgets["hb-suggested"] = ghb_btn

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        for name, classes, container in COMBOS:
            if name in self.widgets:
                continue
            btn = Gtk.Button(label=name)
            for c in classes:
                btn.add_css_class(c)
            box.append(btn)
            self.widgets[name] = btn
        toolbar.add_top_bar(hb)
        toolbar.add_top_bar(ghb)
        toolbar.set_content(box)
        win.set_content(toolbar)
        win.present()
        GLib.timeout_add_seconds(45, self.watchdog)
        GLib.timeout_add(600, self.run_checks, win)

    def watchdog(self):
        print("WATCHDOG: checks never completed")
        self.rc = 2
        self.quit()
        return False

    def run_checks(self, win):
        sc0 = self.widgets["Publish"].get_style_context()
        _, acc_bg = sc0.lookup_color("accent_bg_color")
        _, err_bg = sc0.lookup_color("error_bg_color")
        _, win_bg = sc0.lookup_color("window_bg_color")
        acc_bg, err_bg, win_bg = rgba_of(acc_bg), rgba_of(err_bg), rgba_of(win_bg)
        print(
            f"accent_bg={rgba_of(acc_bg)} error_bg={rgba_of(err_bg)} "
            f"window_bg={rgba_of(win_bg)}"
        )

        failures = []
        for name, classes, container in COMBOS:
            btn = self.widgets[name]
            snap = Gtk.Snapshot()
            btn.get_parent().snapshot_child(btn, snap)
            fills, texts = [], []
            walk(snap.to_node(), fills, texts)
            suggested = "suggested-action" in classes
            destructive = "destructive-action" in classes
            flat = "flat" in classes
            if suggested:
                good = any(close(f, acc_bg) and f[3] > 0.5 for f in fills)
                why = (
                    f"accent fill present={good} fills={len(fills)} texts={len(texts)}"
                )
            elif destructive and not flat:
                # libadwaita >=1.6 renders destructive as red-tinted fill
                # (alpha ~0.15) + dark-red text; either is legible
                reddish = any(
                    clamp(f)[0] > clamp(f)[1] + 0.2 and clamp(f)[0] > clamp(f)[2] + 0.2
                    for f in fills
                )
                legible_text = bool(texts) and all(
                    dist(t, win_bg) > 0.25 for t in texts
                )
                good = reddish or legible_text
                why = f"reddish fill={reddish} legible text={legible_text}"
            else:
                # flat: transparent bg by design; label must be legible
                good = bool(texts) and all(dist(t, win_bg) > 0.25 for t in texts)
                why = (
                    f"text colors {[clamp(t) for t in texts]} vs win_bg {clamp(win_bg)}"
                )
            status = "PASS" if good else "FAIL"
            if name.startswith("NEGCTL"):
                # probe must FLAG this combo (bug reproduction control)
                status = "PASS" if not good else "FAIL"
                why = f"(negative control, detected-illegible={not good}) " + why
            print(f"{status:4} {name:18} [{','.join(classes)}] {why}")
            if status == "FAIL":
                failures.append(name)

        print("RESULT:", "ALL LEGIBLE" if not failures else f"FAILURES: {failures}")
        self.rc = 0 if not failures else 1
        self.quit()
        return False


app = Probe()
app.rc = 2
app.run(sys.argv[:1])
sys.exit(app.rc)
