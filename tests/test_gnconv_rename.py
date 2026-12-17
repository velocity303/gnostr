"""GNOSTR-CONV (t_6a9b3b89): tier-1 tests for tools/gnconv_rename.py.

Fabricates the OLD (legacy) install layout — flat gnostr.db + a second leaf
gnostr/gnostr.db (the community-gateway split), flat applied-packs, and a
`dconf dump` transcript — then asserts the migration maps them onto the
CONV-1 canonical layout. No gi, no live dconf: the dconf runner is stubbed.
"""

import os
import sqlite3
import sys
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "gnconv_rename", ROOT / "tools" / "gnconv_rename.py"
)
assert _spec and _spec.loader
gnconv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gnconv)


DUMP_FIXTURE = """proxy-enabled = true
proxy-host = '127.0.0.1'
proxy-port = 9050

[feed-view/]
collapse-chars = 280

[upload/]
backend = 'blossom'
servers = ['a.onion',
  'b.livingonlinux.tech']
"""


# ---------------------------------------------------------------- dconf


def test_parse_dconf_dump_sections_top_level_and_multiline():
    got = gnconv.parse_dconf_dump(DUMP_FIXTURE)
    assert got["proxy-host"] == "'127.0.0.1'"
    assert got["proxy-enabled"] == "true"
    assert got["feed-view/collapse-chars"] == "280"
    # multi-line array joined back with newlines
    assert got["upload/servers"] == "['a.onion',\n  'b.livingonlinux.tech']"


def test_dconf_write_plan_maps_to_canonical_prefix():
    plan = gnconv.dconf_write_plan(gnconv.parse_dconf_dump(DUMP_FIXTURE))
    paths = [p for p, _v in plan]
    assert "/tech/livingonlinux/gnostr/proxy-host" in paths
    assert "/tech/livingonlinux/gnostr/feed-view/collapse-chars" in paths
    assert all(p.startswith(gnconv.NEW_CONF_PREFIX) for p in paths)
    values = dict(plan)
    assert values["/tech/livingonlinux/gnostr/proxy-port"] == "9050"


def _stub_runner(dump_text):
    calls = []

    def runner(argv, env):
        calls.append((argv, env))
        if argv[:2] == ["dconf", "dump"]:
            return 0, dump_text, ""
        return 0, "", ""

    return runner, calls


def test_run_migration_writes_canonical_dconf_keys(tmp_path):
    runner, calls = _stub_runner(DUMP_FIXTURE)
    share = tmp_path / "share"
    summary = gnconv.run_migration(
        str(share), str(tmp_path / "config"), execute=True, runner=runner
    )
    writes = [a for a, _e in calls if a[0] == "dconf" and a[1] == "write"]
    assert len(writes) == 6  # 3 top-level + 1 feed-view + 2 upload
    assert [
        "dconf",
        "write",
        "/tech/livingonlinux/gnostr/proxy-host",
        "'127.0.0.1'",
    ] in writes
    assert summary["dconf_keys"] == 6
    assert not summary["errors"]


def test_run_migration_dry_run_writes_nothing(tmp_path):
    runner, calls = _stub_runner(DUMP_FIXTURE)
    share = tmp_path / "share"
    summary = gnconv.run_migration(
        str(share), str(tmp_path / "config"), execute=False, runner=runner
    )
    assert not [a for a, _e in calls if a[1] == "write"]
    assert summary["dconf_keys"] == 0


def test_run_migration_missing_dconf_does_not_break_file_migration(tmp_path):
    def runner(argv, env):
        if argv[:2] == ["dconf", "dump"]:
            return 127, "", "dconf: command not found"
        return 0, "", ""

    share = tmp_path / "share"
    share.mkdir()
    (share / "gnostr.db").write_bytes(
        b"SQLite format 3\x00" + b"\0" * 100
    )  # fabricated old-layout db file
    summary = gnconv.run_migration(
        str(share), None, execute=True, runner=runner, log=lambda *a: None
    )
    assert summary["dconf_skipped"]
    # the flat db was moved despite dconf being unavailable
    assert (share / "gnostr" / "gnostr.db").exists()


# ---------------------------------------------------------------- data dirs


def _make_db(path, with_events=True, with_groups=False, rows=0, start=0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path)
    if with_events:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS events " "(id TEXT PRIMARY KEY, content TEXT)"
        )
        for i in range(start, start + rows):
            conn.execute(
                "INSERT OR IGNORE INTO events VALUES (?, ?)",
                (f"evt{i:04d}", f"body {i}"),
            )
    if with_groups:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS group_membership "
            "(pubkey TEXT, coord TEXT, PRIMARY KEY (pubkey, coord))"
        )
        conn.execute("INSERT OR IGNORE INTO group_membership VALUES ('pkA', 'c1')")
    conn.commit()
    conn.close()


def _fabricate_old_layout(tmp_path):
    """Old desktop layout: flat main db (3 events) + leaf gateway db (1 of the
    same events + group tables) + flat applied-packs json."""
    share = tmp_path / "share"
    _make_db(str(share / "gnostr.db"), with_events=True, rows=3)
    _make_db(
        str(share / "gnostr" / "gnostr.db"), with_events=True, with_groups=True, rows=1
    )  # evt0000 duplicated across both dbs
    (share / "gnostr-applied-packs.json").write_text('{"packs": {"a": 1}}')
    return share


def test_build_data_plan_detects_merge_and_move(tmp_path):
    share = _fabricate_old_layout(tmp_path)
    plan = gnconv.build_data_plan(str(share))
    kinds = sorted(a["kind"] for a in plan)
    assert kinds == ["merge_db", "move_file"]


def test_migration_merges_split_dbs_without_losing_rows(tmp_path):
    share = _fabricate_old_layout(tmp_path)
    runner, _calls = _stub_runner("")  # no old dconf keys in this fixture

    summary = gnconv.run_migration(
        str(share), None, execute=True, runner=runner, log=lambda *a: None
    )
    assert not summary["errors"]
    leaf = str(share / "gnostr" / "gnostr.db")

    conn = sqlite3.connect(leaf)
    events = {r[0] for r in conn.execute("SELECT id FROM events")}
    groups = conn.execute("SELECT count(*) FROM group_membership").fetchone()[0]
    conn.close()
    # union of both dbs, duplicate deduped by PK
    assert events == {"evt0000", "evt0001", "evt0002"}
    assert groups == 1
    assert summary["copied_rows"] == 2  # evt0001, evt0002 (evt0000 already there)

    # flat db replaced by backup, leaf backed up too
    assert not (share / "gnostr.db").exists()
    assert (share / "gnostr.db.gnconv-bak").exists()
    assert (share / "gnostr" / "gnostr.db.gnconv-bak").exists()

    # applied-packs landed in the canonical leaf dir
    assert not (share / "gnostr-applied-packs.json").exists()
    assert (
        share / "gnostr" / "gnostr-applied-packs.json"
    ).read_text() == '{"packs": {"a": 1}}'


def test_migration_flat_db_moves_when_leaf_absent(tmp_path):
    share = tmp_path / "share"
    _make_db(str(share / "gnostr.db"), with_events=True, rows=2)
    runner, _calls = _stub_runner("")
    summary = gnconv.run_migration(
        str(share), None, execute=True, runner=runner, log=lambda *a: None
    )
    assert summary["merged_tables"] == 0
    assert (share / "gnostr" / "gnostr.db").exists()
    assert not (share / "gnostr.db").exists()


def test_migration_is_idempotent(tmp_path):
    share = _fabricate_old_layout(tmp_path)
    runner, _calls = _stub_runner("")
    gnconv.run_migration(
        str(share), None, execute=True, runner=runner, log=lambda *a: None
    )
    plan = gnconv.build_data_plan(str(share))
    assert plan == []  # second run: already canonical


def test_merge_schema_mismatch_keeps_inputs_for_review(tmp_path):
    share = tmp_path / "share"
    _make_db(str(share / "gnostr.db"), with_events=True, rows=1)
    # leaf has an INCOMPATIBLE events table (different column arity:
    # SELECT * from a 2-column source into a 3-column table must abort)
    leaf = str(share / "gnostr" / "gnostr.db")
    os.makedirs(os.path.dirname(leaf), exist_ok=True)
    conn = sqlite3.connect(leaf)
    conn.execute("CREATE TABLE events (id TEXT PRIMARY KEY, extra TEXT, more TEXT)")
    conn.commit()
    conn.close()
    runner, _calls = _stub_runner("")
    summary = gnconv.run_migration(
        str(share), None, execute=True, runner=runner, log=lambda *a: None
    )
    assert summary["errors"]  # aborts loudly
    assert (share / "gnostr.db").exists()  # input left in place
    assert (share / "gnostr.db.gnconv-bak").exists()


# ---------------------------------------------------------------- wiring


def test_tool_is_ast_clean_and_stdlib_only():
    import ast

    src = (ROOT / "tools" / "gnconv_rename.py").read_text()
    tree = ast.parse(src)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            imported.add(node.module.split(".")[0])
    allowed = {"argparse", "os", "re", "shutil", "sqlite3", "subprocess", "sys"}
    assert imported <= allowed, f"non-stdlib import: {imported - allowed}"


def test_flatpak_targets_documented_in_docstring():
    src = (ROOT / "tools" / "gnconv_rename.py").read_text()
    assert "~/.var/app/tech.livingonlinux.gnostr/data" in src
    assert "~/.var/app/tech.livingonlinux.gnostr/config" in src
