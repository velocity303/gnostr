# CONV-1 rename procedure — gnostr (James executes)

**Card:** t_6a9b3b89 (GNOSTR-CONV) · **Standard:** `~/Briefcase/VelocityNet/conventions.md` (CONV-1)
**Tool:** `tools/gnconv_rename.py` (stdlib-only, dry-run by default, idempotent)

This PR applies every CONV-1 drift that is NOT an identity rename (product-name
casing `Gnostr`→`gnostr`, gresource prefix, metainfo developer id, gettext
domain). The three surfaces that carry user state stay on their legacy values
in this PR and flip only in a rollout commit James lands together with running
this migration:

| Surface | Legacy (current) | Canonical (CONV-1) | Why deferred |
|---|---|---|---|
| GSettings schema **path** | `/me/velocitynet/Gnostr/` | `/tech/livingonlinux/gnostr/` | dconf values live under the old path; moving without migration loses settings |
| main events DB | `<user_data_dir>/gnostr.db` (flat) | `<user_data_dir>/gnostr/gnostr.db` (leaf) | app reads the flat path today |
| applied-packs state | `<user_data_dir>/gnostr-applied-packs.json` (flat) | `<user_data_dir>/gnostr/gnostr-applied-packs.json` | same |

Not renamed (already canonical): app id `tech.livingonlinux.gnostr`, binary
`gnostr`, desktop key, icon basenames, StartupWMClass, flatpak app-id/command,
metainfo `<id>`, repo name `gnostr`. The schema **id** is unchanged — only its
path drifts, so `Gio.Settings.new("tech.livingonlinux.gnostr")` keeps working.

## Order of operations (critical)

The migration must run BETWEEN installing the flipped build and launching it.
Never launch the flipped build first: it reads the leaf paths only and would
create an empty fresh DB next to your real one.

1. Land the identity-flip commit (schema `path=` in
   `data/tech.livingonlinux.gnostr.gschema.xml`, `db_path` leaf in
   `src/gnostr/database.py` + `src/gnostr/client.py` applied-packs path).
   That commit is prepared separately; James reviews + merges it.
2. Install the flipped build (do NOT launch it yet).
3. Run the migration — dry run first, then `--execute`, then launch.
4. Launch, verify settings + feed history present.
5. Optional cleanup: re-run with `--reset-old` to clear the inert old dconf
   prefix; delete `*.gnconv-bak` backups once confident.

## Desktop install

```bash
python3 tools/gnconv_rename.py                    # dry run: prints the plan
python3 tools/gnconv_rename.py --execute          # applies: dconf copy + file moves/merges
flatpak run tech.livingonlinux.gnostr             # verify settings + history
python3 tools/gnconv_rename.py --execute --reset-old   # optional: clear old prefix
```

Defaults: share home `$XDG_DATA_HOME` (→ `~/.local/share`), config home
`$XDG_CONFIG_HOME` (→ `~/.config`). Host `dconf` CLI reads/writes the keys
directly.

## Librem 5 (flatpak install)

The sandbox homes are on the phone; `dconf` is invoked from the host with its
`XDG_CONFIG_HOME` pointed into the sandbox (the sandbox dconf db is a plain
sqlite file under `config/`):

```bash
ssh librem5
python3 gnconv_rename.py \
  --share-home ~/.var/app/tech.livingonlinux.gnostr/data \
  --config-home ~/.var/app/tech.livingonlinux.gnostr/config
# review the printed plan, then:
python3 gnconv_rename.py --execute \
  --share-home ~/.var/app/tech.livingonlinux.gnostr/data \
  --config-home ~/.var/app/tech.livingonlinux.gnostr/config
flatpak run tech.livingonlinux.gnostr   # verify
```

(No `--execute` = dry run: the plan is printed, nothing is written.)

## What the tool does

- **dconf:** dumps every key under `/me/velocitynet/Gnostr/`, rewrites each to
  `/tech/livingonlinux/gnostr/`. Old values stay inert (harmless);
  `--reset-old` clears them only after a clean `--execute`.
- **DB:** flat `gnostr.db` alone → plain move (+`-wal`/`-shm` sidecars).
  Flat AND leaf `gnostr.db` both present (the split-brain the groups gateway
  already created) → table-by-table merge of the flat file INTO the leaf with
  `INSERT OR IGNORE` on primary keys; tables absent from the leaf are created
  from the source schema. A schema mismatch on a shared table aborts that
  TABLE with a logged error and leaves the flat input in place for review —
  the tool never destroys an input it could not merge.
- **Backups:** every merged/removed file is copied to `<name>.gnconv-bak`
  first. Idempotent: a second run reports "already canonical".
- **Conflicts:** applied-packs JSON present in both locations → leaf wins,
  error is logged, nothing is overwritten.

Tested against a fabricated old-layout fixture in `tests/test_gnconv_rename.py`
(split-brain merge with a duplicated row, flat-only move, schema-mismatch
abort, dconf transcript round-trip, dry-run and idempotency).
