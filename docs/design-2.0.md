# Project Vault 2.0: one secrets folder, synced copies

Status: stages 1 to 3 built (CLI and the Secrets view in the window); stage 4 planned.

## The problem

Project Vault 1.x backs up the gitignored files it finds in your projects. Many
of those files also live in a secrets folder (`~/Documents/_Secrets`): a
project's `key.properties` is a copy of `android-signing/<app>/keystore.properties`,
and so on. The two copies are edited separately and drift apart, and some
secrets (keystores) exist only inside a project.

## The idea

- The **secrets folder** (`_Secrets`, set as `SECRETS=` in the config) holds the
  **master copy** of every secret. It is the one place you manage them.
- A project keeps a **real file** (not a symlink) at the path its tools expect.
  Project Vault keeps that copy and its master identical, in both directions.
- `_Secrets/pairs.txt` says which master belongs at which project path:

  ```text
  # master (inside _Secrets)                 ->  copy (inside your projects folder)
  android-signing/shop/keystore.properties  ->  acme/shop-app/android/key.properties
  projects/acme/shop-app/.env                  ->  acme/shop-app/.env
  ```

  One master can have several copies; a copy has one master.
- A file that belongs to one project only is kept at
  `_Secrets/projects/<its path in the projects folder>`.

Real copies, not symlinks, because a symlink breaks in a Docker build context,
is replaced by tools that rewrite the file (`flutterfire configure`), and leaves
the project without its file when the secrets folder is missing.

## Sync rules (`vault sync`, every 15 minutes and by hand)

Project Vault remembers the content (SHA-256) each pair had when it was last in
sync (`.state/pairs.tsv`). For each pair:

| Master | Copy | Action |
|---|---|---|
| same as copy | same as master | nothing |
| changed | unchanged since last sync | master → copy |
| unchanged | changed since last sync | copy → master |
| changed | changed (or never synced, and different) | **conflict**: nothing is written; `vault check` shows it; `vault resolve` settles it |
| present | missing, its folder exists | master → copy (fresh clone, new Mac) |
| present | missing, its folder is gone | nothing (project not on this Mac) |
| missing | present | copy → master (master put back) |

**Nothing is ever deleted.** Before a file is overwritten, its content is saved in
`history/` as `<name>.before-sync_<date>` unless the vault already holds that
exact content. The backup itself still runs after the pair step, so masters and
project copies both keep every version, as in 1.x.

## Commands

| Command | What it does |
|---|---|
| `vault check [--all]` | Read-only report: every pair and its state, conflicts, project files not in `_Secrets` yet (and which ones already have an identical file there), keystores outside `_Secrets`, server `.env` mirror status. |
| `vault adopt <project or file> [--to <master>] [--dry-run]` | Puts a project's secret files under `_Secrets` and pairs them. A file identical to one already in `_Secrets` is paired with that one; otherwise its master is `projects/<path>`. Its version history is copied to the master. The project file is not changed. |
| `vault pair <master> <copy> [--keep master\|project]` | Adds one pair by hand. If both exist and differ, `--keep` says which content wins (the other is saved in history). |
| `vault unpair <copy>` | Removes a pair. Both files stay as they are. |
| `vault resolve <copy> --keep master\|project` | Settles a conflict; the losing content is saved in history. |

## Stages

1. **`vault check`** (read-only). Built.
2. **`adopt`, `pair`, `unpair`, `resolve`, two-way sync in `vault sync`.** Built.
3. **Secrets view in the window**: the same report and actions (adopt with a
   preview, settle conflicts, unpair, version history), and server snapshots.
   Built. Editing a master in place comes later.
4. **One folder**: move the vault's history, logs and state into
   `_Secrets/.vault/` and retire `_ProjectVault/` (copy, verify, then switch;
   the old folder is kept until you remove it). Faster sync with file-change
   notifications instead of every 15 minutes.

Server `.env` files in `servers/env/` are snapshots of what is on each server,
not masters of your local `.env`. They are never paired; `vault check` only
reports their status from `servers/env/INDEX.yaml`.
