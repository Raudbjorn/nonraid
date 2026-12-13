#!/usr/bin/env bash
# Sync the `upstream` branch with UnRAID's latest GPL driver drop.
#
#   tools/vendor-sync.sh --check              # is there a newer release?
#   tools/vendor-sync.sh                      # fetch + commit onto upstream
#   tools/vendor-sync.sh --version 7.2.8      # a specific release
#
# Only the seven files the `upstream` branch tracks are fetched, straight out of
# the release zip over HTTP ranges (~150 KB of a 1.2 GB image).
set -euo pipefail

REPO_ROOT=$(git rev-parse --show-toplevel)
FETCH=${FETCH:-$REPO_ROOT/tools/unraid_src_fetch.py}
UPSTREAM_REF=${UPSTREAM_REF:-origin/upstream}
BRANCH=stable
CHECK_ONLY=0
VERSION=()

while [[ $# -gt 0 ]]; do
  case $1 in
    --check)   CHECK_ONLY=1; shift ;;
    --version) VERSION=(--version "$2"); shift 2 ;;
    --line)    VERSION+=(--line "$2"); shift 2 ;;
    --branch)  BRANCH=$2; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 64 ;;
  esac
done

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

# What is on the upstream branch now?
have_msg=$(git log -1 --format=%s "$UPSTREAM_REF")
have_kver=$(sed -n 's/^vendor: add linux-\([^ ]*\)-Unraid.*/\1/p' <<<"$have_msg")
have_rel=$(sed -n 's/.*(unRAIDServer-\(.*\))$/\1/p' <<<"$have_msg")
echo "have: unRAIDServer-${have_rel:-?} / linux-${have_kver:-?}"

# What is published now? (also lands the files in $WORK/vendor)
python3 "$FETCH" --branch "$BRANCH" "${VERSION[@]}" --out "$WORK/vendor" | tee "$WORK/log"
want_rel=$(sed -n 's/^release  *\([^ ]*\) .*/\1/p' "$WORK/log")
want_kver=$(sed -n 's/.*kernel \(.*\)$/\1/p' "$WORK/log" | head -1)

if [[ "$want_rel" == "$have_rel" ]]; then
  echo "up to date"
  exit 0
fi
echo "want: unRAIDServer-$want_rel / linux-$want_kver"

# Compare against the tracked copies before touching git.
git -C "$REPO_ROOT" archive "$UPSTREAM_REF" vendor | tar -x -C "$WORK" --one-top-level=old
if diff -rq "$WORK/old/vendor" "$WORK/vendor" >"$WORK/diff" 2>&1; then
  echo "release differs but vendored files are byte-identical - nothing to commit"
  exit 0
fi
sed 's/^/  /' "$WORK/diff"
if [[ $CHECK_ONLY -eq 1 ]]; then
  exit 10   # "update available" - usable as a CI / cron signal
fi

# Commit onto upstream in a throwaway worktree so the current checkout is untouched.
WT=$WORK/wt
git -C "$REPO_ROOT" worktree add --detach "$WT" "$UPSTREAM_REF" >/dev/null
trap 'git -C "$REPO_ROOT" worktree remove --force "$WT" 2>/dev/null; rm -rf "$WORK"' EXIT
rm -rf "$WT/vendor"
cp -a "$WORK/vendor" "$WT/vendor"
git -C "$WT" add -A vendor
git -C "$WT" commit -m "vendor: add linux-$want_kver-Unraid patches (unRAIDServer-$want_rel)"
new=$(git -C "$WT" rev-parse HEAD)
git -C "$REPO_ROOT" branch -f upstream-next "$new"

cat <<EOF

committed $new -> local branch upstream-next

next:
  git push <remote> upstream-next:upstream
  git rebase --onto upstream-next $UPSTREAM_REF nonraid-6.18   # driver branch
  # then copy the rebased driver onto main:
  git checkout main
  git checkout nonraid-6.18 -- md_unraid.c md_unraid.h unraid.c   # into md_nonraid/6.18/
  make modules
EOF
