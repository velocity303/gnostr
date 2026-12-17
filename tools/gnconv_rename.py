#!/usr/bin/env python3
"""
gnconv_rename.py — CONV-1 rename migration for gnostr (PREPARATION tool).

Moves user state from the legacy identity locations to the CONV-1 canonical
ones. The app-code flip (schema path, DB path, applied-packs path) lands in a
separate rollout commit that ships WITH this migration; until then the app
still reads the old locations, so the procedure is: install the new build,
DO NOT launch it, run this tool, then launch.

Mappings (old -> new):
  dconf keys      /me/velocitynet/Gnostr/  ->  /tech/livingonlinux/gnostr/
  events db       <share>/gnostr.db        ->  <share>/gnostr/gnostr.db
                  (if BOTH exist — the community gateway already writes the
                   leaf path — the two sqlite files are merged table-by-table
                   with INSERT OR IGNORE on the primary keys)
  applied packs   <share>/gnostr-applied-packs.json
                                ->  <share>/gnostr/gnostr-applied-packs.json

Idempotent: a second run finds nothing to do. Default is a dry run; nothing
is written without --execute. Every input file that is merged or removed is
first copied to a sibling <name>.gnconv-bak backup. dconf old values are left
in place (inert); pass --reset-old to clear them after you have verified.

Targets:
  desktop   : defaults ($XDG_DATA_HOME / $XDG_CONFIG_HOME)
  flatpak   : --share-home ~/.var/app/tech.livingonlinux.gnostr/data
              --config-home ~/.var/app/tech.livingonlinux.gnostr/config
              (host `dconf` CLI reads the sandbox dconf db through the
               config-home override — no flatpak/spawn needed)

Stdlib only. See docs/gnconv-rename-procedure.md for the exact runbook.
Tests: tests/test_gnconv_rename.py
"""

import argparse
import os
import re
import shutil
import sqlite3
import subprocess
import sys

APP_ID = "tech.livingonlinux.gnostr"
OLD_CONF_PREFIX = "/me/velocitynet/Gnostr/"
NEW_CONF_PREFIX = "/tech/livingonlinux/gnostr/"
DATA_LEAF = "gnostr"  # canonical leaf dir under the share home
TABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# --------------------------------------------------------------------------
# dconf dump parsing (pure, testable without dconf present)
# --------------------------------------------------------------------------


def parse_dconf_dump(text):
    """Parse `dconf dump <prefix>` output.

    Returns {rel_path: gvariant_text} where rel_path keeps the section dir,
    e.g. {"proxy-host": "'127.0.0.1'", "feed-view/collapse-chars": "280"}.
    Multi-line values (arrays) are joined back with newlines.
    """
    entries = {}
    section = ""
    last_rel = None
    for raw in text.splitlines():
        if not raw.strip():
            last_rel = None
            continue
        if raw.startswith("[") and raw.rstrip().endswith("/]"):
            section = raw.strip()[1:-2].strip("/")
            section = section + "/" if section else ""
            last_rel = None
            continue
        if raw[:1] in (" ", "\t") and last_rel is not None:
            entries[last_rel] += "\n" + raw.rstrip()
            continue
        key, sep, value = raw.partition("=")
        if not sep:
            continue
        rel = section + key.strip()
        entries[rel] = value.strip()
        last_rel = rel
    return entries


def dconf_write_plan(dump_map):
    """Map parsed dump entries to (new_abs_path, value) dconf-write pairs."""
    return [(NEW_CONF_PREFIX + rel, value) for rel, value in sorted(dump_map.items())]


# --------------------------------------------------------------------------
# data-dir plan (pure, testable against fabricated layouts)
# --------------------------------------------------------------------------


def build_data_plan(share_dir):
    """Return ordered actions to bring share_dir to the canonical layout.

    action kinds:
      move_db       : flat db absent leaf -> plain move (plus sidecars)
      merge_db      : both flat + leaf exist -> merge flat INTO leaf, keep backups
      move_file     : applied-packs json -> leaf dir
    """
    canonical = os.path.join(share_dir, DATA_LEAF)
    flat_db = os.path.join(share_dir, "gnostr.db")
    leaf_db = os.path.join(canonical, "gnostr.db")
    flat_packs = os.path.join(share_dir, "gnostr-applied-packs.json")
    leaf_packs = os.path.join(canonical, "gnostr-applied-packs.json")

    actions = []
    if os.path.exists(flat_db):
        if os.path.exists(leaf_db):
            actions.append({"kind": "merge_db", "src": flat_db, "dst": leaf_db})
        else:
            actions.append({"kind": "move_db", "src": flat_db, "dst": leaf_db})
    if os.path.exists(flat_packs):
        if os.path.exists(leaf_packs):
            actions.append(
                {"kind": "skip_conflict", "src": flat_packs, "dst": leaf_packs}
            )
        else:
            actions.append({"kind": "move_file", "src": flat_packs, "dst": leaf_packs})
    return actions


def sqlite_table_names(conn, schema="main"):
    rows = conn.execute(
        f"SELECT name FROM {schema}.sqlite_master "
        "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return [r[0] for r in rows]


def merge_sqlite(src_path, dst_path, log):
    """Merge every table/row of src into dst (INSERT OR IGNORE on PKs).

    Tables missing from dst are created with src's schema. Schema drift on a
    shared table aborts that TABLE (with an error logged) but never touches
    the inputs beyond the .gnconv-bak backups — the caller then leaves the
    flat file in place for human review.
    Returns (merged_tables, copied_rows, errors).
    """
    errors = []
    merged = 0
    copied = 0
    conn = sqlite3.connect(dst_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")  # order-independent inserts
        conn.execute("ATTACH DATABASE ? AS src", (src_path,))
        dst_tables = set(sqlite_table_names(conn, "main"))
        src_cur = conn.execute(
            "SELECT name, sql FROM src.sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        src_tables = src_cur.fetchall()
        for name, sql in src_tables:
            if not TABLE_NAME_RE.match(name):
                errors.append(f"{name}: illegal table name, skipped")
                continue
            try:
                if name not in dst_tables and sql:
                    conn.execute(sql)  # executes against main by default
                quoted = '"%s"' % name
                before = conn.execute(f"SELECT count(*) FROM main.{quoted}").fetchone()[
                    0
                ]
                conn.execute(
                    f"INSERT OR IGNORE INTO main.{quoted} SELECT * FROM src.{quoted}"
                )
                after = conn.execute(f"SELECT count(*) FROM main.{quoted}").fetchone()[
                    0
                ]
                copied += after - before
                merged += 1
                log(f"    table {name}: +{after - before} rows (now {after})")
            except sqlite3.Error as exc:  # schema mismatch etc.
                errors.append(f"{name}: {exc}")
        conn.commit()
        conn.execute("DETACH DATABASE src")
    finally:
        conn.close()
    return merged, copied, errors


# --------------------------------------------------------------------------
# execution
# --------------------------------------------------------------------------


def default_runner(argv, env):
    proc = subprocess.run(argv, capture_output=True, text=True, env=env)
    return proc.returncode, proc.stdout, proc.stderr


def run_migration(
    share_dir, config_home=None, execute=False, runner=None, reset_old=False, log=print
):
    """Full migration. Returns dict summary. Raises SystemExit(2) on hard error."""
    runner = runner or default_runner
    env = os.environ.copy()
    if config_home:
        env["XDG_CONFIG_HOME"] = config_home

    summary = {
        "dconf_keys": 0,
        "merged_tables": 0,
        "copied_rows": 0,
        "moved": [],
        "errors": [],
        "dconf_skipped": False,
    }

    # ---- dconf keys -------------------------------------------------------
    rc, out, err = runner(["dconf", "dump", OLD_CONF_PREFIX], env)
    if rc != 0:
        # No dconf CLI or no old keys: warn, do not fail the file migration.
        summary["dconf_skipped"] = True
        summary["errors"].append(f"dconf dump failed rc={rc}: {err.strip()}")
        log(f"  ! dconf skipped: {err.strip()}")
    else:
        plan = dconf_write_plan(parse_dconf_dump(out))
        log(f"  dconf: {len(plan)} key(s) {OLD_CONF_PREFIX} -> {NEW_CONF_PREFIX}")
        for path, value in plan:
            log(f"    write {path} = {value}")
            if execute:
                rc, _o, e2 = runner(["dconf", "write", path, value], env)
                if rc != 0:
                    summary["errors"].append(f"dconf write {path}: {e2.strip()}")
                else:
                    summary["dconf_keys"] += 1
        if execute and reset_old and not summary["errors"]:
            rc, _o, e3 = runner(["dconf", "reset", "-f", OLD_CONF_PREFIX], env)
            if rc != 0:
                summary["errors"].append(f"dconf reset: {e3.strip()}")

    # ---- data files -------------------------------------------------------
    actions = build_data_plan(share_dir)
    if not actions:
        log("  data: already canonical (nothing to do)")
    for act in actions:
        log(f"  data {act['kind']}: {act['src']} -> {act['dst']}")
        if not execute:
            continue
        os.makedirs(os.path.dirname(act["dst"]), exist_ok=True)
        if act["kind"] == "skip_conflict":
            summary["errors"].append(
                f"applied-packs exists in BOTH locations, kept leaf: {act['dst']}"
            )
            continue
        if act["kind"] == "move_db":
            shutil.copy2(act["src"], act["src"] + ".gnconv-bak")
            shutil.move(act["src"], act["dst"])
            for suffix in ("-wal", "-shm"):
                if os.path.exists(act["src"] + suffix):
                    shutil.move(act["src"] + suffix, act["dst"] + suffix)
            summary["moved"].append(act["dst"])
        elif act["kind"] == "move_file":
            shutil.copy2(act["src"], act["src"] + ".gnconv-bak")
            shutil.move(act["src"], act["dst"])
            summary["moved"].append(act["dst"])
        elif act["kind"] == "merge_db":
            shutil.copy2(act["src"], act["src"] + ".gnconv-bak")
            shutil.copy2(act["dst"], act["dst"] + ".gnconv-bak")
            merged, copied, errs = merge_sqlite(act["src"], act["dst"], log)
            summary["merged_tables"] += merged
            summary["copied_rows"] += copied
            summary["errors"].extend(errs)
            if errs:
                # Leave the flat db in place; backups already exist.
                log("  ! merge errors — flat db left untouched for review")
                continue
            os.unlink(act["src"])
            for suffix in ("-wal", "-shm"):
                if os.path.exists(act["src"] + suffix):
                    os.unlink(act["src"] + suffix)
            summary["moved"].append(act["dst"])

    return summary


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="CONV-1 rename migration for gnostr (run BEFORE launching "
        "the new build; see docs/gnconv-rename-procedure.md)."
    )
    ap.add_argument(
        "--execute",
        action="store_true",
        help="apply the plan (default: dry run, prints the plan only)",
    )
    ap.add_argument(
        "--share-home",
        default=None,
        help="data dir: default $XDG_DATA_HOME/~/.local/share; "
        "flatpak: ~/.var/app/tech.livingonlinux.gnostr/data",
    )
    ap.add_argument(
        "--config-home",
        default=None,
        help="config dir for dconf: default $XDG_CONFIG_HOME; "
        "flatpak: ~/.var/app/tech.livingonlinux.gnostr/config",
    )
    ap.add_argument(
        "--reset-old",
        action="store_true",
        help="after a successful --execute, dconf reset -f the old prefix",
    )
    args = ap.parse_args(argv)

    share = (
        args.share_home
        or os.environ.get("XDG_DATA_HOME")
        or os.path.join(os.path.expanduser("~"), ".local", "share")
    )
    config = (
        args.config_home
        or os.environ.get("XDG_CONFIG_HOME")
        or os.path.join(os.path.expanduser("~"), ".config")
    )

    mode = "EXECUTE" if args.execute else "DRY RUN"
    print(f"gnconv_rename ({mode})")
    print(f"  share-home : {share}")
    print(f"  config-home: {config}")

    summary = run_migration(
        share, config, execute=args.execute, reset_old=args.reset_old
    )
    print(f"  dconf keys written : {summary['dconf_keys']}")
    print(
        f"  db tables merged   : {summary['merged_tables']} "
        f"(+{summary['copied_rows']} rows)"
    )
    print(f"  files moved        : {len(summary['moved'])}")
    if summary["errors"]:
        print("  errors:")
        for e in summary["errors"]:
            print(f"    - {e}")
        return 2
    if not args.execute:
        print("  dry run — pass --execute to apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
