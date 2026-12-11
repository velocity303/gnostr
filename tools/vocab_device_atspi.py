#!/usr/bin/env python3
"""AT-SPI driver for gnostr vocabulary device evidence (run on the device).

Subcommands:
  windows              list gnostr top-level frames + visibility
  click NAME           doAction on the first node named NAME (whole app)
  clicklast NAME       doAction on NAME inside the LAST top-level frame
                       (dialogs are appended last; avoids matching the
                       same label behind the dialog)
  unnamed [N]          doAction on the Nth unnamed push button (gear icon
                       has no accessible name)

Copy to /tmp on the device: scp tools/vocab_device_atspi.py purism@HOST:/tmp/
"""
import sys

import pyatspi


def app():
    for a in pyatspi.Registry.getDesktop(0):
        try:
            if (a.name or "").lower().startswith("gnostr"):
                return a
        except Exception:
            pass
    return None


def frames():
    a = app()
    if a is None:
        print("NO GNOSTR APP")
        return
    for i in range(a.childCount):
        try:
            fr = a.getChildAtIndex(i)
            st = fr.getState().getStates()
            print(
                f"frame {fr.name!r} visible={pyatspi.STATE_VISIBLE in st}"
                f" showing={pyatspi.STATE_SHOWING in st}"
            )
        except Exception as e:
            print("err", e)


def _click_named(root, target):
    try:
        if (root.name or "").strip().lower() == target.lower():
            root.queryAction().doAction(0)
            print(f"clicked {root.name!r}")
            return True
    except Exception:
        pass
    for i in range(root.childCount):
        if _click_named(root.getChildAtIndex(i), target):
            return True
    return False


def click_named(target):
    a = app()
    if a is None or not any(
        _click_named(a.getChildAtIndex(i), target) for i in range(a.childCount)
    ):
        print("NOT FOUND:", target)
        sys.exit(1)


def click_last(target):
    a = app()
    if a is None or a.childCount == 0:
        print("NO APP")
        sys.exit(1)
    last = a.getChildAtIndex(a.childCount - 1)
    print(f"last frame: {last.name!r}")
    if not _click_named(last, target):
        print("NOT FOUND in last frame")
        sys.exit(1)


def click_unnamed(want):
    seen = [0]

    def walk(n):
        try:
            if n.getRoleName() == "push button" and not (n.name or "").strip():
                if seen[0] == want:
                    n.queryAction().doAction(0)
                    print(f"clicked unnamed button #{want}")
                    return True
                seen[0] += 1
        except Exception:
            return False
        for i in range(n.childCount):
            if walk(n.getChildAtIndex(i)):
                return True
        return False

    a = app()
    if a is None or not any(
        walk(a.getChildAtIndex(i)) for i in range(a.childCount)
    ):
        print("NOT FOUND")
        sys.exit(1)


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "windows":
        frames()
    elif cmd == "click":
        click_named(sys.argv[2])
    elif cmd == "clicklast":
        click_last(sys.argv[2])
    elif cmd == "unnamed":
        click_unnamed(int(sys.argv[2]) if len(sys.argv) > 2 else 0)
    else:
        sys.exit(__doc__)
