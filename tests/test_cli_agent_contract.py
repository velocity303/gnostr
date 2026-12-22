"""
GNOSTR-AGT gn-15: agent CLI contract tests (docs/agent-contract.md).

Tier-1: the whole command surface runs in-process against the in-memory
fake relay (fakes.py) through the REAL client publish/read paths — token
bucket, OK-acks, NIP-37 wrap fetch, draft_target_relays, kind-5 supersede.
The suite's spine:

* JSON round-trips for every read verb + the scripted draft -> publish ->
  read-back demo (contract §7; run this file with -s for the envelopes).
* Contract §5 extended to the CLI: stdout/stderr/files never carry a
  secret, even with --verbose; the parser has no key flag; the module
  source opens no socket and writes no file except the --body-file read.
* Publish verbs refuse to run without an explicit --account matching the
  custody identity — no implicit default identity (contract §3).

Exit codes per contract §4: 0 ok / 2 usage+validation / 3 custody /
4 environment / 5 timeout.
"""

import hashlib
import io
import json
import pathlib
import sys
import time
import types
from contextlib import redirect_stderr, redirect_stdout

import fakes
import pytest

from gnostr import cli, nostr_utils

# Deterministic test identity (sha256 of a label — no entropy needed).
PRIV_HEX = hashlib.sha256(b"gn15 agent contract test seed").hexdigest()
PUB_HEX = nostr_utils.get_public_key(PRIV_HEX)
NSECH = nostr_utils.hex_to_nsec(PRIV_HEX)
NPUB = nostr_utils.hex_to_npub(PUB_HEX)

OTHER_PRIV = hashlib.sha256(b"gn15 other author").hexdigest()
OTHER_PUB = nostr_utils.get_public_key(OTHER_PRIV)

BODY_TEXT = (
    "# Agent longform demo\n\n"
    "This article was drafted by an agent through the gnostr CLI "
    "without a GUI and without the private key ever leaving the "
    "keyring custody chain. It is long enough to be a real 30023 post.\n\n"
    "## Method\n\nDraft as kind-31234, publish as kind-30023, read back.\n"
)


# ---------------------------------------------------------------------------
# fixture: headless client + shim-backed real key_manager + CLI session
# ---------------------------------------------------------------------------


def _install_shimmed_key_manager(monkeypatch):
    """Exec key_manager.py fresh against the harness gi/Secret shims and
    swap it in as gnostr.key_manager. cli.py imports key_manager inside the
    function, so the swap takes effect for _load_keyring_identity too — the
    REAL KeyManager code path is exercised, not a stub."""
    km_path = (
        pathlib.Path(fakes.__file__).resolve().parents[1]
        / "src"
        / "gnostr"
        / "key_manager.py"
    )
    ns = {"__name__": "gnostr.key_manager", "__package__": "gnostr"}
    exec(compile(km_path.read_text(encoding="utf-8"), str(km_path), "exec"), ns)
    mod = types.ModuleType("gnostr.key_manager")
    mod.__dict__.update({k: v for k, v in ns.items() if not k.startswith("__")})
    monkeypatch.setitem(sys.modules, "gnostr.key_manager", mod)
    return getattr(mod, "KeyManager")


@pytest.fixture()
def env(monkeypatch, tmp_path):
    harness = fakes.build_headless_client(
        monkeypatch, tmp_path, keypair=(PRIV_HEX, PUB_HEX)
    )
    fakes.ShimSecret._store.clear()  # fresh custody per test
    key_manager = _install_shimmed_key_manager(monkeypatch)
    session = cli.AgentSession(harness.client, harness.pump, timeout=3.0)
    return harness, session, key_manager


def seed_note(harness, author_priv, author_pub, content, created=None):
    return harness.seed_event(
        {
            "pubkey": author_pub,
            "kind": 1,
            "created_at": created or int(time.time()),
            "tags": [],
            "content": content,
        },
        author_priv,
    )


def run_cli(argv, session):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.run(argv, session=session)
    return code, out.getvalue(), err.getvalue()


def run_ok(argv, session):
    """Run a verb expected to succeed; return its JSON envelope data."""
    code, out, err = run_cli(argv, session)
    assert code == 0, f"exit {code}: {err}"
    envelope = json.loads(out)
    assert envelope["ok"] is True
    return envelope


# ---------------------------------------------------------------------------
# read verbs: JSON round-trips
# ---------------------------------------------------------------------------


def test_account_list_json(env):
    harness, session, key_manager = env
    key_manager.save_key(PRIV_HEX)
    envelope = run_ok(["--json", "account", "list"], session)
    accounts = envelope["data"]["accounts"]
    assert any(a["npub"] == NPUB and a["signable"] for a in accounts)


def test_profile_get_round_trip(env):
    harness, session, _ = env
    harness.seed_event(
        {
            "pubkey": PUB_HEX,
            "kind": 0,
            "created_at": int(time.time()),
            "tags": [],
            "content": json.dumps({"name": "gn15", "display_name": "GNOSTR-AGT test"}),
        },
        PRIV_HEX,
    )
    envelope = run_ok(["--json", "profile", "get", NPUB], session)
    assert envelope["data"]["npub"] == NPUB
    assert envelope["data"]["profile"]["display_name"] == "GNOSTR-AGT test"


def test_profile_not_found_exit_code(env):
    _harness, session, _ = env
    code, _out, err = run_cli(
        ["profile", "get", nostr_utils.hex_to_npub(OTHER_PUB)], session
    )
    assert code in (4, 5)
    assert err.startswith("error: ")


def test_feed_notes_author_filter_and_limit(env):
    harness, session, _ = env
    seed_note(harness, PRIV_HEX, PUB_HEX, "note from account A")
    seed_note(harness, OTHER_PRIV, OTHER_PUB, "note from author B")
    envelope = run_ok(["--json", "feed", "notes", "--since-hours", "1"], session)
    assert envelope["data"]["count"] == 2
    envelope = run_ok(
        ["--json", "feed", "notes", "--author", NPUB, "--since-hours", "1"], session
    )
    notes = envelope["data"]["notes"]
    assert [n["content"] for n in notes] == ["note from account A"]
    envelope = run_ok(
        ["--json", "feed", "notes", "--since", str(int(time.time()) + 3600)], session
    )
    assert envelope["data"]["count"] == 0


def test_feed_notes_human_mode_has_no_ansi(env):
    harness, session, _ = env
    seed_note(harness, PRIV_HEX, PUB_HEX, "plain human line")
    code, out, err = run_cli(["feed", "notes", "--since-hours", "1"], session)
    assert code == 0
    assert "\x1b" not in out + err
    assert "plain human line" in out


# ---------------------------------------------------------------------------
# contract §7 demo: draft -> publish -> read back a 30023 (--json only)
# ---------------------------------------------------------------------------


def test_agent_sequence_draft_publish_readback(env, capsys):
    harness, session, key_manager = env
    key_manager.save_key(PRIV_HEX)

    draft = run_ok(
        [
            "--json",
            "--verbose",
            "--timeout",
            "3",
            "article",
            "draft",
            "--account",
            NPUB,
            "--title",
            "Agent longform demo",
            "--body",
            BODY_TEXT,
            "--d",
            "gn15-demo",
            "--tag",
            "linux",
        ],
        session,
    )
    assert draft["data"]["d"] == "gn15-demo"
    wrap_id = draft["data"]["draft_wrap_id"]

    drafts = run_ok(["--json", "article", "list-drafts"], session)
    rows = drafts["data"]["drafts"]
    assert any(r["wrap_id"] == wrap_id and r["d"] == "gn15-demo" for r in rows)

    published = run_ok(
        [
            "--json",
            "--timeout",
            "3",
            "article",
            "publish-draft",
            "--account",
            NPUB,
            "--d",
            "gn15-demo",
        ],
        session,
    )
    article_id = published["data"]["article_id"]
    assert published["data"]["readback_verified"] is True

    readback = run_ok(["--json", "article", "get", "--id", article_id], session)
    article = readback["data"]["articles"][0]
    assert article["content"] == BODY_TEXT
    assert article["title"] == "Agent longform demo"
    assert article["d"] == "gn15-demo"
    assert article["author"] == PUB_HEX

    # by-coordinate lookup works too
    by_coord = run_ok(
        ["--json", "article", "get", "--a", f"30023:{NPUB}:gn15-demo"],
        session,
    )
    assert by_coord["data"]["articles"][0]["id"] == article_id

    # the publish fans into feed articles, and the wrap was superseded:
    articles = run_ok(["--json", "feed", "articles"], session)
    assert any(a["id"] == article_id for a in articles["data"]["articles"])
    after = run_ok(["--json", "article", "list-drafts"], session)
    assert after["data"]["drafts"] == []

    # Demo transcript for the PR body: capsys swallows a plain print, so
    # the envelope lines are written to the REAL stdout — `pytest -s`
    # redirects that to the run log, where the transcript is captured
    # byte-for-byte from this exact fixture run.
    if sys.__stdout__ is not None:
        sys.__stdout__.write(
            "\n=== gn-15 scripted demo (--json envelopes) ===\n"
            + "\n".join(
                json.dumps(envelope)
                for envelope in (draft, drafts, published, readback)
            )
            + "\n"
        )
    capsys.readouterr()  # drop run_cli's own copies; keep the transcript clean


def test_publish_by_wrap_selectors(env):
    harness, session, key_manager = env
    key_manager.save_key(NSECH)  # nsec-format custody must also work
    draft = run_ok(
        [
            "--json",
            "--timeout",
            "3",
            "article",
            "draft",
            "--account",
            PUB_HEX,  # 64-hex accepted too
            "--title",
            "wrap selector",
            "--body",
            "short body words",
        ],
        session,
    )
    wrap_id = draft["data"]["draft_wrap_id"]
    published = run_ok(
        [
            "--json",
            "--timeout",
            "3",
            "article",
            "publish-draft",
            "--account",
            NPUB,
            "--wrap",
            wrap_id,
        ],
        session,
    )
    assert published["data"]["readback_verified"] is True


def test_body_file_input(env):
    harness, session, key_manager = env
    key_manager.save_key(PRIV_HEX)
    body_path = harness.tmp_path / "article.md"
    body_path.write_text("Body read from a file by the agent.\n", "utf-8")
    draft = run_ok(
        [
            "--json",
            "--timeout",
            "3",
            "article",
            "draft",
            "--account",
            NPUB,
            "--title",
            "from file",
            "--body-file",
            str(body_path),
        ],
        session,
    )
    assert draft["data"]["word_count"] >= 6


# ---------------------------------------------------------------------------
# contract §3: account selection is mandatory, never an implicit identity
# ---------------------------------------------------------------------------


def test_missing_account_flag_is_usage_error(env):
    _harness, session, _ = env
    with pytest.raises(SystemExit) as excinfo:
        run_cli(["article", "draft", "--title", "t", "--body", "b"], session)
    assert excinfo.value.code == 2


def test_account_mismatch_refused(env):
    harness, session, key_manager = env
    key_manager.save_key(PRIV_HEX)
    code, _out, err = run_cli(
        [
            "article",
            "draft",
            "--account",
            nostr_utils.hex_to_npub(OTHER_PUB),
            "--title",
            "t",
            "--body",
            "b",
        ],
        session,
    )
    assert code == 3
    assert "does not match" in err
    # nothing was published: relay store has only whatever we seeded (0 here)
    assert not any(
        ev.get("kind") == 31234
        for ev in list(harness.servers.values())[0].events.values()
    )


def test_no_custody_no_publish(monkeypatch, tmp_path):
    # client WITHOUT keys: publish verbs exit 3 before touching a relay
    harness = fakes.build_headless_client(monkeypatch, tmp_path)
    session = cli.AgentSession(harness.client, harness.pump, timeout=1.0)
    code, _out, err = run_cli(
        ["article", "publish-draft", "--account", NPUB, "--d", "x"], session
    )
    assert code == 3


# ---------------------------------------------------------------------------
# contract §4: exit codes on validation and relay misses
# ---------------------------------------------------------------------------


def test_validation_exit_codes(env):
    harness, session, key_manager = env
    key_manager.save_key(PRIV_HEX)
    code, _o, err = run_cli(
        ["article", "draft", "--account", NPUB, "--title", "t"], session
    )
    assert code == 2 and "body" in err
    code, _o, err = run_cli(
        ["article", "draft", "--account", NPUB, "--title", "t", "--body", "   "],
        session,
    )
    assert code == 2
    code, _o, err = run_cli(
        [
            "article",
            "draft",
            "--account",
            NPUB,
            "--title",
            "t",
            "--body",
            "b",
            "--draft-expiration",
            str(31 * 86400),
        ],
        session,
    )
    assert code == 2 and "NIP-37" in err
    code, _o, err = run_cli(["article", "get", "--id", "deadbeef"], session)
    assert code == 2
    code, _o, err = run_cli(["article", "get", "--a", "1:bad"], session)
    assert code == 2


def test_article_not_found_is_timeout(env):
    _harness, session, _ = env
    missing_id = hashlib.sha256(b"no such article").hexdigest()
    code, _out, err = run_cli(
        ["--timeout", "1", "article", "get", "--id", missing_id], session
    )
    assert code == 5


def test_no_matching_draft_is_timeout(env):
    harness, session, key_manager = env
    key_manager.save_key(PRIV_HEX)
    code, _out, err = run_cli(
        [
            "--timeout",
            "1",
            "article",
            "publish-draft",
            "--account",
            NPUB,
            "--d",
            "ghost",
        ],
        session,
    )
    assert code == 5


def test_json_error_envelope_shape(env):
    _harness, session, _ = env
    code, out, _err = run_cli(
        [
            "--json",
            "--timeout",
            "1",
            "article",
            "get",
            "--id",
            hashlib.sha256(b"x").hexdigest(),
        ],
        session,
    )
    envelope = json.loads(out)
    assert envelope["ok"] is False
    assert envelope["code"] == 5
    assert code == 5


# ---------------------------------------------------------------------------
# contract §5: no secret ever leaves custody — stdout, stderr, or files
# ---------------------------------------------------------------------------


def test_parser_has_no_key_flags(env):
    _harness, session, _ = env
    for bad in ("--nsec", "--privkey", "--priv", "--secret", "--key"):
        with pytest.raises(SystemExit) as excinfo:
            run_cli([bad, "deadbeef", "account", "list"], session)
        assert excinfo.value.code == 2


def test_verbose_never_prints_secrets(env):
    harness, session, key_manager = env
    key_manager.save_key(NSECH)
    seed_note(harness, PRIV_HEX, PUB_HEX, "feed under verbose")
    secrets = [PRIV_HEX, NSECH]
    outputs = []
    argvs = [
        ["--json", "--verbose", "account", "list"],
        ["--verbose", "--json", "feed", "notes", "--since-hours", "1"],
        ["--verbose", "--json", "profile", "get", NPUB],
        ["--verbose", "profile", "get", nostr_utils.hex_to_npub(OTHER_PUB)],
        ["--verbose", "article", "get", "--id", "short"],
        ["--verbose", "--json", "article", "list-drafts"],
        [
            "--verbose",
            "--timeout",
            "1",
            "article",
            "publish-draft",
            "--account",
            nostr_utils.hex_to_npub(OTHER_PUB),
            "--d",
            "x",
        ],
    ]
    for argv in argvs:
        _code, out, err = run_cli(argv, session)
        outputs.append(out + err)
    blob = "\n".join(outputs)
    for secret in secrets:
        assert secret not in blob, f"CLI leaked {secret[:8]}…"
    # positive control: custody really held the secret during the run
    assert any(NSECH in value for value in fakes.ShimSecret._store.values())


def test_secrets_never_written_to_disk(env):
    harness, session, key_manager = env
    key_manager.save_key(NSECH)
    run_ok(
        [
            "--json",
            "--timeout",
            "3",
            "article",
            "draft",
            "--account",
            NPUB,
            "--title",
            "disk test",
            "--body",
            "words for the disk leak test",
        ],
        session,
    )
    secrets = [PRIV_HEX, NSECH]
    for path in harness.tmp_path.rglob("*"):
        if path.is_file():
            data = path.read_text(errors="ignore")
            for secret in secrets:
                assert secret not in data, f"secret landed in {path}"


def test_no_second_publisher_in_cli_source():
    """The CLI must ride gnostr's existing client funnel, never open its own
    relay path or write files (contract §6: reuse existing retry code)."""
    import ast
    import inspect

    src = inspect.getsource(cli)
    # Scan CODE only: parse and drop docstrings (comments vanish with
    # unparse), so prose documenting the reuse can't trip the code bans.
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(
            node,
            (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        ):
            body = getattr(node, "body", None)
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body.pop(0)
    stripped = ast.unparse(tree).replace("_open_session", "")
    for forbidden in (
        "import socket",
        "import ssl",
        "websocket",
        "urllib",
        "requests",
        "subprocess",
        "asyncio",
        "pending_publishes",
        "save_config",
        "open(",
        "write_text",
        "write_bytes",
        ".write(",
    ):
        assert forbidden not in stripped, f"cli.py contains {forbidden!r}"
    # Positive side: publishes go through the client's sign+dispatch funnel
    # and the longform draft composer.
    assert "_dispatch_signed" in src
    assert "publish_draft_article" in src


def test_relay_override_is_session_only():
    """--relay is applied in _open_session only, and that region touches no
    config writer — a static guarantee that overrides are never persisted."""
    import inspect

    src = inspect.getsource(cli._open_session)
    assert "config.json" not in src
    assert "save" not in src


def test_keyring_formats_round_trip(env):
    _harness, _session, key_manager = env
    # hex custody (login dialog path)
    fakes.ShimSecret._store.clear()
    key_manager.save_key(PRIV_HEX)
    priv, pub = cli._load_keyring_identity()
    assert (priv, pub) == (PRIV_HEX, PUB_HEX)
    # nsec custody (older path) — mirrors main.py normalization
    fakes.ShimSecret._store.clear()
    key_manager.save_key(NSECH)
    priv, pub = cli._load_keyring_identity()
    assert (priv, pub) == (PRIV_HEX, PUB_HEX)
    # empty keyring
    fakes.ShimSecret._store.clear()
    assert cli._load_keyring_identity() == (None, None)
