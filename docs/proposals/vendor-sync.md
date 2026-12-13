# Proposal: automated vendor-drop sync

Status: draft, 2026-08-03. Prototypes in `docs/proposals/vendor-sync/`, working and
verified against live releases. Nothing here is wired into the build or CI yet.

## Problem

The `upstream` branch is a hand-maintained mirror of UnRAID's GPL driver drop: one
commit per release, seven files. Producing one commit currently means downloading a
1.2 GB release image, unsquashing it, and copying files out by hand — so drops land
late and irregularly. `upstream` is at unRAIDServer-7.3.0 / linux-6.18.29 while
7.3.2 / linux-6.18.38 has been out since 2026-07-08.

Two secondary problems fall out of the same gap:

- Nobody can cheaply answer "is there a new drop, and does it actually change the
  driver?" — so the answer defaults to "unknown", and rebases get deferred.
- `md_nonraid/6.X/` on `main` is a manual copy of the `nonraid-6.X` branch tip with
  nothing enforcing that it stays a copy. Today it is byte-equal; nothing guarantees
  tomorrow.

## What was discovered

Full endpoint inventory, with probed status codes, is in
`docs/proposals/vendor-sync/endpoints.txt`. The load-bearing findings:

1. **`https://releases.unraid.net/json` is the only reliable "what is current"
   source.** `https://stable.dl.unraid.net/unRAIDServer.plg` — the URL a plugin
   would poll — still advertises 7.0.1 from Feb 2025. Requires a `User-Agent`;
   default urllib gets 403.
2. **The download path segment is an opaque token, not the `sha256` field.** The
   URL cannot be constructed from version alone; it must come from the feed's
   `url` field. Guessing with `sha256` 404s.
3. **`releases.unraid.net/dl/...` ignores `Range`** (200 + full 1.19 GB body). The
   same object on `https://<branch>.dl.unraid.net/<ver>/<token>/...` honours it
   (206). Rewriting `/dl/<branch>/<rest>` to `<branch>.dl.unraid.net/<rest>` is
   what makes everything below possible.
4. **Every `bz*` member is STORED (zip method 0) for 7.0.0+**, so the squashfs
   inside is addressable by absolute byte offset. 6.12.x and older use DEFLATE —
   no random access there.
5. **The drop moved.** 7.3.x ships it in `bzmodules` (zstd squashfs) as `config`;
   7.0–7.2 ship it in `bzfirmware` (xz squashfs) as `.config`. `DEVELOPMENT.md`
   documents only the old layout, and the DigitalOcean Space it links now 403s.
6. **The per-release `.plg` (16 KB) carries `<!ENTITY kernel "6.18.38-Unraid">`** —
   the kernel version is answerable without touching the image at all.

Consequence: the seven vendored files can be read out of a published release for
**150,552 bytes in 15 HTTP requests — 0.013% of the zip**. Verified byte-identical
to `unsquashfs` output from the real image.

## Evidence that the churn filter matters

Two drops were pulled and diffed against what `upstream` already carries:

| comparison | driver + patches | `config` |
|---|---|---|
| 7.3.0 / 6.18.29 (vendored) → 7.3.2 / 6.18.38 | 1 line per file — `Copyright (C) 2006-2019/2020` → `2006-2026` | 22 lines: version string, gcc 15.2→15.3, binutils, rustc |
| 7.1.2 / 6.12.24 (vendored) → 7.2.8 / 6.12.98 | **byte-identical** | 118 lines |

Three `.patch` files unchanged across both. So: seven releases and 74 kernel point
releases on the 6.12 line produced *zero* driver changes. A sync tool that cannot
say "this drop is cosmetic" will generate rebase work that buys nothing.

## Proposed work

### P0 — the fetcher (`tools/unraid_src_fetch.py`)

Prototype exists and works. Feed → mirror rewrite → zip central directory →
squashfs superblock/inode/directory/fragment walk → the seven vendored files.
Pure stdlib plus `zstandard`; xz and gzip squashfs handled via `lzma`/`zlib`.

```
tools/unraid_src_fetch.py                        # newest stable, report only
tools/unraid_src_fetch.py --line 7.2 --out /tmp/v   # pin a release line
tools/unraid_src_fetch.py --version 7.0.1 --all-files
```

Open design questions for review:

- **Dependency.** `zstandard` is the only non-stdlib import, and only 7.3.x needs
  it. Options: (a) require it, (b) shell out to `zstd -d`, (c) fall back to
  range-downloading just the `bzmodules` member (772 MB) and running `unsquashfs`.
  Recommend (a) with (b) as fallback — (c) defeats the purpose.
- **Format coverage.** The reader handles basic + extended inodes, fragments,
  sparse blocks. It does not handle zip64 or squashfs xattrs; neither appears in
  any current release. It should fail loudly rather than silently truncate.

### P1 — the sync wrapper (`tools/vendor-sync.sh`)

Prototype exists. Parses the last `vendor:` commit subject on `origin/upstream`,
fetches the newest release, diffs, and — unless `--check` — commits the drop in a
throwaway `git worktree` so the working checkout is untouched.

```
tools/vendor-sync.sh --check     # exit 0 = current, 10 = update available
tools/vendor-sync.sh             # commits to local branch upstream-next
```

The commit subject follows the existing convention exactly:
`vendor: add linux-<kver>-Unraid patches (unRAIDServer-<rel>)`, which is also what
makes the state machine work — the branch's own history is the "what do we have"
record, no extra state file.

Cheap-check optimisation worth adding: for `--check`, read the kernel version from
the per-release `.plg` (16 KB) instead of walking the squashfs. Poll cost drops to
~41 KB total and the walk only runs when a drop is actually being taken.

### P2 — CI

Two jobs, both small:

1. **`vendor-check.yml`** — weekly schedule + manual dispatch. Runs
   `tools/vendor-sync.sh --check`; on exit 10, opens (or updates) an issue naming
   the release, the kernel version, and which of the seven files changed. Optional
   escalation: push `upstream-next` and open a PR against `upstream` automatically,
   since the branch content is mechanical.
2. **`vendor-invariant.yml`** — on every PR touching `md_nonraid/`, assert that
   `main:md_nonraid/6.X/{md_unraid.c,md_unraid.h,unraid.c}` is byte-equal to
   `origin/nonraid-6.X:md_nonraid/*`. This invariant is documented in `CLAUDE.md`
   and the per-directory `README.md`s but nothing enforces it. Cost: three
   `git show | cmp` per kernel line.

### P3 — classification and provenance

- **Cosmetic-vs-functional classifier.** Given the evidence above, `--check`
  should distinguish "driver changed" from "only comments/copyright/`config`
  changed" and exit differently. Implementation can be blunt and honest: strip
  comment-only and whitespace-only hunks, and if nothing remains, report cosmetic.
  A cosmetic drop still gets vendored (the `upstream` branch is a mirror; it should
  mirror) but does not need a driver-branch rebase or a `main` copy.
- **Provenance record.** Commit trailers or a `vendor/PROVENANCE.json` capturing
  release version, date, token, feed `md5`/`sha256`/`size`, source member
  (`bzmodules` vs `bzfirmware`), and per-file sha256. Makes a drop reproducible by
  anyone without re-deriving where the files came from. Note the honest limit: the
  published `md5`/`sha256` cover the whole zip, and partial reads cannot verify
  them — the record is for audit, not integrity proof.

### P4 — maintainer aids

- **Rebase briefing.** On a new drop, auto-generate the diff between the previous
  and current vendored driver, so the person rebasing `nonraid-6.X` sees upstream's
  actual changes separately from their own patches.
- **Config drift report.** Diff `vendor/config` between drops and surface only
  `CONFIG_*` options the driver or `raid6` copy depends on. Most of the 118-line
  6.12 delta was noise; the signal (e.g. new `CONFIG_RUSTC_HAS_*`, toolchain bumps)
  is a handful of lines.
- **Release-line map.** Encode which UnRAID line feeds which branch, so
  `--line` is not folklore:

  | UnRAID line | kernel | NonRAID branch |
  |---|---|---|
  | 7.3.x | 6.18.x | `nonraid-6.18` |
  | 7.1.x – 7.2.x | 6.12.x | `nonraid-6.12` (historical; `main` routes >6.8 to `6.18/`) |
  | 7.0.x | 6.6.x | `nonraid-6.6` |
  | 6.12.x | 6.1.x | `nonraid-6.1` |

  Note that release recency and version order disagree: 7.2.8 (2026-07-29) is newer
  by date than 7.3.2 (2026-07-08). Sort by version, select line explicitly.

### P5 — documentation fix

`DEVELOPMENT.md` currently instructs `wget` from the DigitalOcean Space (403) and
`unsquashfs -d patches bzfirmware src` (wrong member for 7.3.x). Replace with the
feed + fetcher flow, keeping the manual `unsquashfs` path documented as the
fallback for 6.12.x images where members are deflated.

## Verification already done

Run in a throwaway `--shared` clone; the working repo was not modified.

- Remote-fetched 7.3.2 files are byte-identical to `unsquashfs` output from a
  locally held `unRAIDServer-7.3.2-x86_64` image.
- Fetcher smoke-tested on 7.3.2, 7.2.8, 7.1.4, 7.0.1 — ~75 KB each. 6.12.15 fails
  by design (deflated member), with a clear error.
- `vendor-sync.sh --check` reported the 7.3.0 → 7.3.2 gap and exited 10.
- `vendor-sync.sh` produced `vendor: add linux-6.18.38-Unraid patches
  (unRAIDServer-7.3.2)`, 4 files changed, 15 insertions, 13 deletions.
- `git rebase --onto upstream-next origin/upstream nonraid-6.18` replayed all 10
  driver commits with **zero conflicts**.
- `main:md_nonraid/6.18/*` confirmed byte-equal to `origin/nonraid-6.18:md_nonraid/*`
  before the rebase, so the `main` copy step is a clean three-file update.

## Not claimed

- **Not tested:** nothing was compiled. `make modules` was not run against the
  7.3.2 drop, on any kernel. "Rebases cleanly" is a statement about text, not about
  a working module.
- **Not proven:** that the copyright-only driver diff is the *whole* functional
  story. The comparison covers the seven vendored files; UnRAID could change
  behaviour through kernel `config` or through patches this project does not
  vendor, and that would not show up here.
- **Not proven:** integrity of partially fetched files. Nothing upstream publishes
  a per-file hash, and the zip-level `md5`/`sha256` cannot be checked without the
  full download. The 7.3.2 files were validated by comparison against a local
  image; future drops would have no such witness.
- **Residual risk:** the fetcher depends on undocumented behaviour — the token in
  the feed's `url`, the branch-subdomain mirror honouring `Range`, and members
  being STORED. Any of these can change without notice. The CDN was already
  observed answering 200 to a range request on a cold edge; the prototype retries,
  but a permanent change would break the tool silently unless the "server ignored
  Range" path stays a hard error.
- **New dependency:** `zstandard` (plus `lzma`/`zlib` from stdlib) enters the
  tooling path, and CI would gain scheduled network access to two third-party
  hosts.
- **Not addressed:** 6.12.x and older images. Those need the full download; the
  proposal does not improve them.
