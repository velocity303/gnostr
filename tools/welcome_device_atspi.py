#!/usr/bin/env python3
"""AT-SPI driver for Welcome Wizard device evidence (run on the device).

Superset of vocab_device_atspi.py: adds `has TEXT` (exit 0 when any node in a
frame named FRAME contains TEXT) and `noframe NAME` (exit 0 when NO top-level
frame is named NAME) for assertion-friendly host scripts.

Subcommands:
  windows                 list gnostr top-level frames + visibility
  frame NAME              exit 0 when a top-level frame is named NAME
  noframe NAME            exit 0 when NO top-level frame is named NAME
  click NAME              doAction on first node named NAME (whole app)
  clicklast NAME          doAction on NAME inside the LAST top-level frame
  unnamed [N]             doAction on the Nth unnamed push button
  has FRAME TEXT          exit 0 when frame FRAME contains node named TEXT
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
        return []
    out = []
    for i in range(a.childCount):
        try:
            fr = a.getChildAtIndex(i)
            st = fr.getState().getStates()
            out.append((fr.name or "", pyatspi.STATE_VISIBLE in st))
        except Exception:
            pass
    return out


def _iter_nodes(root):
    yield root
    for i in range(root.childCount):
        try:
            yield from _iter_nodes(root.getChildAtIndex(i))
        except Exception:
            pass


def _last_frame():
    a = app()
    if a is None or a.childCount == 0:
        return None
    return a.getChildAtIndex(a.childCount - 1)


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


def main():
    cmd = sys.argv[1]
    if cmd == "windows":
        for name, vis in frames():
            print(f"frame {name!r} visible={vis}")
    elif cmd == "frame":
        hit = [n for n, v in frames() if n == sys.argv[2] and v]
        print("FRAMES:" + ",".join(n for n, _ in frames()))
        sys.exit(0 if hit else 1)
    elif cmd == "noframe":
        hit = [n for n, v in frames() if n == sys.argv[2] and v]
        print("FRAMES:" + ",".join(n for n, _ in frames()))
        sys.exit(1 if hit else 0)
    elif cmd == "click":
        a = app()
        sys.exit(0 if a and _click_named(a, sys.argv[2]) else 1)
    elif cmd == "clicklast":
        fr = _last_frame()
        sys.exit(0 if fr and _click_named(fr, sys.argv[2]) else 1)
    elif cmd == "unnamed":
        want = int(sys.argv[2]) if len(sys.argv) > 2 else 0
        seen = [0]

        def hunt(root):
            for n in _iter_nodes(root):
                try:
                    if (
                        n.getRole() == pyatspi.ROLE_PUSH_BUTTON
                        and not (n.name or "").strip()
                    ):
                        if seen[0] == want:
                            n.queryAction().doAction(0)
                            print("clicked unnamed button")
                            return True
                        seen[0] += 1
                except Exception:
                    pass
            return False

        a = app()
        sys.exit(0 if a and hunt(a) else 1)
    elif cmd == "has":
        frame_name, text = sys.argv[2], sys.argv[3]
        a = app()
        if a is None:
            sys.exit(1)
        for i in range(a.childCount):
            fr = a.getChildAtIndex(i)
            if (fr.name or "") != frame_name:
                continue
            for n in _iter_nodes(fr):
                if text.lower() in (n.name or "").lower():
                    print(f"FOUND {text!r} in frame {frame_name!r}")
                    sys.exit(0)
        print(f"NOT FOUND {text!r} in frame {frame_name!r}")
        sys.exit(1)
    else:
        print("unknown cmd")
        sys.exit(2)


main()
