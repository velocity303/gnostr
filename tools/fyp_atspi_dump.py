#!/usr/bin/env python3
"""Dump the SHOWING text of the gnostr app tree (run on the device).

Screen-legible evidence companion for fyp_device_evidence.sh: grim proves
pixels changed, this proves WHICH text is on screen — no vision model
required. Only nodes with STATE_SHOWING are walked, so hidden NavigationView
pages cannot leak into the dump.
"""
import pyatspi

KEEP = ("label", "entry", "push button", "heading", "link", "text", "password text")


def app():
    for a in pyatspi.Registry.getDesktop(0):
        try:
            if (a.name or "").lower().startswith("gnostr"):
                return a
        except Exception:
            pass
    return None


out = []


def walk(n):
    try:
        st = n.getState().getStates()
        if pyatspi.STATE_SHOWING not in st:
            return
    except Exception:
        return
    try:
        role = n.getRoleName()
    except Exception:
        role = "?"
    s = ""
    try:
        if hasattr(n, "queryText"):
            t = n.queryText()
            s = t.getText(0, t.characterCount)
    except Exception:
        pass
    s = (s or (n.name or "")).strip()
    if s and role in KEEP:
        out.append(f"{role}: {s}")
    for i in range(n.childCount):
        try:
            walk(n.getChildAtIndex(i))
        except Exception:
            pass


a = app()
if a is None:
    print("NO GNOSTR APP")
else:
    walk(a)
seen = set()
for line in out:
    if line not in seen:
        seen.add(line)
        print(line)
