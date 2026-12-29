"""REL-R1: release job hardening (spec docs/specs/release-pipeline-v1.md §3,
§8 R1; acceptance V1/V1b/V2/V5).

Tier-1: no real GTK, no network. The workflow gate logic is EXECUTED as a
shell script against temp trees (V1/V1b/V5 are behavioral vectors, not string
greps), and the About-dialog version helper is ast-extracted from dialogs.py
(house pattern — importing the real gnostr package pulls window.ui's
compiled GResource, absent outside an installed build).
"""

import ast
import os
import subprocess
import sys
import types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOW = os.path.join(REPO, ".gitea", "workflows", "release-flatpak.yaml")
DIALOGS = os.path.join(REPO, "src", "gnostr", "dialogs.py")


def _workflow():
    with open(WORKFLOW, encoding="utf-8") as f:
        return f.read()


def _run_block(marker):
    """Extract the `run: |` block of the step/job whose line contains
    `marker`: the indented lines after `run: |` until the next dedent."""
    lines = _workflow().splitlines()
    try:
        i = next(i for i, ln in enumerate(lines) if marker in ln)
    except StopIteration:
        raise AssertionError("marker not found in workflow: %r" % marker)
    # find the run: | line after the marker
    while i < len(lines) and not lines[i].strip().startswith("run: |"):
        i += 1
    assert i < len(lines), "no run: | after %r" % marker
    run_indent = len(lines[i]) - len(lines[i].lstrip())
    i += 1
    block = []
    while i < len(lines):
        ln = lines[i]
        if ln.strip() and (len(ln) - len(ln.lstrip())) <= run_indent:
            break
        block.append(ln)
        i += 1
    assert block, "empty run block for %r" % marker
    # dedent to the block's own indentation
    indents = [len(b) - len(b.lstrip()) for b in block if b.strip()]
    base = min(indents)
    return "\n".join(b[base:] if b.strip() else "" for b in block) + "\n"


def _bash(script, env=None, cwd=None):
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
        cwd=cwd,
    )


# --------------------------------------------------------------------------
# V1 — version gate: tag != __version__ reddens the job before any build work
# --------------------------------------------------------------------------


def _tree_with_version(tmp_path, version):
    pkg = tmp_path / "src" / "gnostr"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "%s"\n' % version)
    return tmp_path


def test_version_gate_passes_on_match(tmp_path):
    tree = _tree_with_version(tmp_path, "0.4.0")
    r = _bash(
        _run_block("Version gate"), env={"GITHUB_REF_NAME": "v0.4.0"}, cwd=str(tree)
    )
    assert r.returncode == 0, r.stderr
    assert "version gate OK" in r.stdout


def test_version_gate_fails_on_mismatch(tmp_path):
    # the real-world trap: tag v0.3.0 while __version__ is still 0.1.0
    tree = _tree_with_version(tmp_path, "0.1.0")
    r = _bash(
        _run_block("Version gate"), env={"GITHUB_REF_NAME": "v0.3.0"}, cwd=str(tree)
    )
    assert r.returncode == 1
    assert "::error::version gate" in r.stdout


def test_version_gate_runs_before_build(tmp_path):
    src = _workflow()
    gate = src.index("Version gate")
    build = src.index("Build flatpak bundle")
    assert gate < build, "the gate must precede the build step"


# --------------------------------------------------------------------------
# V1b — rc promotion (spec §9 V1b, rev 2): the gate compares the tag BASE
# (trailing -rcN stripped) against __version__, so the §2.1 rc->final
# promotion — two tags, one commit — passes BOTH legs without re-cutting.
# --------------------------------------------------------------------------


def test_rc_tag_passes_on_base_mirror(tmp_path):
    # promotion leg 1: v0.5.0-rc1 against a mirror holding the base 0.5.0
    tree = _tree_with_version(tmp_path, "0.5.0")
    r = _bash(
        _run_block("Version gate"), env={"GITHUB_REF_NAME": "v0.5.0-rc1"}, cwd=str(tree)
    )
    assert r.returncode == 0, r.stderr
    assert "version gate OK" in r.stdout


def test_final_tag_passes_on_same_tree(tmp_path):
    # promotion leg 2: the final tag on the SAME commit also passes
    tree = _tree_with_version(tmp_path, "0.5.0")
    r = _bash(
        _run_block("Version gate"), env={"GITHUB_REF_NAME": "v0.5.0"}, cwd=str(tree)
    )
    assert r.returncode == 0, r.stderr
    assert "version gate OK" in r.stdout


def test_rc_tag_wrong_base_fails(tmp_path):
    tree = _tree_with_version(tmp_path, "0.5.0")
    r = _bash(
        _run_block("Version gate"), env={"GITHUB_REF_NAME": "v0.5.1-rc1"}, cwd=str(tree)
    )
    assert r.returncode == 1
    assert "::error::version gate" in r.stdout


def test_beta_suffix_is_not_sanctioned(tmp_path):
    # only -rcN is stripped; the prerelease vocabulary stays closed
    tree = _tree_with_version(tmp_path, "0.5.0")
    r = _bash(
        _run_block("Version gate"),
        env={"GITHUB_REF_NAME": "v0.5.0-beta1"},
        cwd=str(tree),
    )
    assert r.returncode == 1


def test_rc_sufficed_mirror_fails(tmp_path):
    # __version__ never carries an rc suffix (spec §2.2 rev 2)
    tree = _tree_with_version(tmp_path, "0.5.0-rc1")
    r = _bash(
        _run_block("Version gate"), env={"GITHUB_REF_NAME": "v0.5.0"}, cwd=str(tree)
    )
    assert r.returncode == 1


# --------------------------------------------------------------------------
# V5 — prerelease flag: -rc tags -> prerelease true, plain tags -> false
# --------------------------------------------------------------------------


def _prerelease_for(ref):
    # execute the workflow's own PRERELEASE computation (the two lines that
    # define it) rather than re-implementing the rule here
    wf = _workflow()
    lines = [
        ln.strip()
        for ln in wf.splitlines()
        if ln.strip().startswith(("PRERELEASE=false", 'case "$GITHUB_REF_NAME" in'))
    ]
    assert len(lines) == 2, "PRERELEASE computation missing from workflow"
    script = "\n".join(lines) + '\necho "$PRERELEASE"\n'
    r = _bash(script, env={"GITHUB_REF_NAME": ref})
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_prerelease_true_for_rc_tag():
    assert _prerelease_for("v0.5.0-rc1") == "true"


def test_prerelease_false_for_plain_tag():
    assert _prerelease_for("v0.5.0") == "false"


def test_release_payload_requests_generated_notes():
    wf = _workflow()
    # the JSON is embedded in a shell double-quoted string: quotes are \"
    assert '\\"generate_release_notes\\":true' in wf
    assert '\\"prerelease\\":$PRERELEASE' in wf


# --------------------------------------------------------------------------
# V2 — aggregate SHA256SUMS: one asset, bare filenames, sha256sum -c works
# --------------------------------------------------------------------------


def test_checksums_job_waits_for_both_arches():
    wf = _workflow()
    assert "checksums:" in wf
    job = wf[wf.index("checksums:") :]
    assert "needs: build" in job


def test_checksums_file_uses_bare_filenames(tmp_path):
    # functional V2: the exact command the job runs must produce a file that
    # `sha256sum -c` verifies in the same directory (bare names, no ./)
    (tmp_path / "gnostr-0.4.0-amd64.flatpak").write_bytes(b"amd64 bundle")
    (tmp_path / "gnostr-0.4.0-arm64.flatpak").write_bytes(b"arm64 bundle")
    r = _bash(
        "sha256sum *.flatpak > SHA256SUMS.txt && sha256sum -c SHA256SUMS.txt",
        cwd=str(tmp_path),
    )
    assert r.returncode == 0, r.stderr
    assert ": OK" in r.stdout
    content = (tmp_path / "SHA256SUMS.txt").read_text()
    assert "./" not in content


def test_checksums_job_uploads_the_aggregate_asset():
    wf = _workflow()
    assert "SHA256SUMS.txt" in wf
    job = wf[wf.index("checksums:") :]
    assert "filename=SHA256SUMS.txt" in job


# --------------------------------------------------------------------------
# §3.4 x-app-version injection; §3.5 no github push
# --------------------------------------------------------------------------


def test_x_app_version_injected_before_build_export():
    block = _run_block("Build flatpak bundle")
    assert "x-app-version=${VERSION}" in block
    assert block.index("x-app-version") < block.index("flatpak build-export")


def test_workflow_never_pushes_to_github():
    # §3.5: mirror sync is human-gated; CI must not touch the github remote
    wf = _workflow()
    assert "git push" not in wf
    assert "github.com" not in wf


# --------------------------------------------------------------------------
# §2.3 — About-dialog version read: get_application_version() or __version__
# --------------------------------------------------------------------------


def _extract_app_version():
    """ast-extract the app_version function from dialogs.py and exec it with
    fake Gio + a fake package providing __version__."""
    with open(DIALOGS, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    fn = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "app_version"
    )
    src = ast.get_source_segment(open(DIALOGS, encoding="utf-8").read(), fn)
    assert src is not None, "app_version not found in dialogs.py"
    fake_pkg = types.ModuleType("fakegnostr")
    setattr(fake_pkg, "__version__", "0.4.0")
    fake_pkg.__path__ = []
    sys.modules["fakegnostr"] = fake_pkg
    ns = {"__package__": "fakegnostr", "__name__": "fakegnostr.dialogs"}

    class _App:
        def __init__(self, v):
            self._v = v

        def get_application_version(self):
            return self._v

    class _Gio:
        default = None

        class Application:
            @staticmethod
            def get_default():
                return _Gio.default

    ns["Gio"] = _Gio
    exec(compile(src, DIALOGS, "exec"), ns)
    return ns["app_version"], _App, _Gio


def test_app_version_prefers_application_version():
    app_version, _App, _Gio = _extract_app_version()
    assert app_version(_App("0.4.0")) == "0.4.0"


def test_app_version_falls_back_to_dunder_version():
    app_version, _App, _Gio = _extract_app_version()
    # unset application version (empty string) -> __version__ mirror
    assert app_version(_App("")) == "0.4.0"
    # no application object at all -> same fallback
    _Gio.default = None
    assert app_version(None) == "0.4.0"


def test_app_version_survives_a_raising_application():
    app_version, _App, _Gio = _extract_app_version()

    class _Boom(_App):
        def get_application_version(self):
            raise RuntimeError("no session bus")

    assert app_version(_Boom(None)) == "0.4.0"


def test_about_dialog_reads_the_version_helper():
    src = open(DIALOGS, encoding="utf-8").read()
    about = src[src.index("def on_about_clicked") :]
    assert "Adw.AboutDialog(" in about
    assert "version=app_version()" in about


# ---------------------------------------------------------------------------
# VER-SYNC (t_072729e9, §2.3 amendment): the version baked into the build
# artifact takes precedence over the application object and the in-repo
# mirror, so Settings always shows the version of the build actually running.
# ---------------------------------------------------------------------------


def _stamp(tmp_path, content):
    f = tmp_path / "VERSION"
    f.write_text(content)
    return str(f)


def test_app_version_prefers_the_bundled_version_file(tmp_path):
    app_version, _App, _Gio = _extract_app_version()
    # beats even a surfaced get_application_version(): the artifact wins
    got = app_version(
        _App("0.9.9"),
        version_file=_stamp(tmp_path, "v0.3.0-497-gabd16a1-dirty\n"),
    )
    assert got == "v0.3.0-497-gabd16a1-dirty"


def test_app_version_strips_the_bundled_version_file(tmp_path):
    app_version, _App, _Gio = _extract_app_version()
    assert (
        app_version(None, version_file=_stamp(tmp_path, "  v0.3.0  \n\n")) == "v0.3.0"
    )


def test_app_version_empty_bundled_file_falls_through(tmp_path):
    app_version, _App, _Gio = _extract_app_version()
    assert app_version(_App("0.4.1"), version_file=_stamp(tmp_path, "")) == "0.4.1"


def test_app_version_whitespace_only_bundled_file_falls_through(tmp_path):
    app_version, _App, _Gio = _extract_app_version()
    # whitespace-only == malformed == falls through, never a blank version
    _Gio.default = None
    assert app_version(None, version_file=_stamp(tmp_path, " \n\t ")) == "0.4.0"


def test_app_version_missing_bundled_file_falls_through(tmp_path):
    app_version, _App, _Gio = _extract_app_version()
    assert app_version(_App(""), version_file=str(tmp_path / "absent")) == "0.4.0"


def test_app_version_unreadable_bundled_path_falls_through(tmp_path):
    app_version, _App, _Gio = _extract_app_version()
    # a directory at the path is an OSError on open(): must fall through
    assert app_version(_App(""), version_file=str(tmp_path)) == "0.4.0"


def test_app_version_default_read_path_is_the_bundle_location():
    # production reads exactly where meson installs the stamp
    src = open(DIALOGS, encoding="utf-8").read()
    assert 'def app_version(app=None, version_file="/app/share/gnostr/VERSION"):' in src


def test_meson_installs_the_version_stamp_next_to_the_modules():
    src = open(os.path.join(REPO, "meson.build"), encoding="utf-8").read()
    assert "install_data('VERSION', install_dir: pkgdatadir / 'gnostr')" in src
    # install_data must stay guarded: meson errors on a missing source, and a
    # dev checkout with no deploy run must still configure cleanly
    idx = src.index("install_data('VERSION'")
    assert "fs.exists" in src[max(0, idx - 400) : idx]


def test_version_stamp_is_build_output_never_committed():
    ignore = open(os.path.join(REPO, ".gitignore"), encoding="utf-8").read()
    assert "VERSION" in [line.strip() for line in ignore.splitlines()]


def test_deploy_script_stamps_version_from_git_describe():
    script = open(
        os.path.join(REPO, "scripts", "deploy_gnostr.sh"), encoding="utf-8"
    ).read()
    assert "git describe --tags --always --dirty > VERSION" in script
    # git describe degrades to a bare sha against a stale tag list — the
    # deploy fetch must bring tags
    assert "git fetch --tags" in script
    # and the deploy must prove the stamp actually landed in the bundle
    assert "share/gnostr/VERSION" in script


def test_release_workflow_bakes_the_exact_tag_into_the_bundle():
    block = _run_block("Build flatpak bundle")
    assert 'echo "$VERSION" > VERSION' in block
    # the stamp must exist before flatpak-builder copies the source tree
    assert block.index('echo "$VERSION" > VERSION') < block.index("flatpak-builder")


def test_git_describe_produces_the_acceptance_shape(tmp_path):
    # behavioral check behind the acceptance example "v0.3.0-245-gabd16a1":
    # tag + 1 commit describes as v9.9.9-1-g<sha> (no -dirty on a clean tree)
    git = "git -c user.email=ci@example.com -c user.name=ci"
    r = _bash(
        f"cd {tmp_path} && {git} init -q repo && cd repo && echo a > a.txt && {git} add a.txt && "
        f"{git} commit -qm base && {git} tag v9.9.9 && echo b > b.txt && {git} add b.txt && "
        f"{git} commit -qm work && git describe --tags --always --dirty",
        cwd=str(tmp_path),
    )
    assert r.returncode == 0, r.stderr
    out = r.stdout.strip()
    assert out.startswith("v9.9.9-1-g"), out
    assert not out.endswith("-dirty"), out
