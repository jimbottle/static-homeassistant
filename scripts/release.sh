#!/usr/bin/env bash
# Cuts a release in two steps. main takes changes only through a pull request
# with green checks, so the version bump and the changelog land as one.
#
#   scripts/release.sh X.Y.Z       1. prepare: from a clean main in sync with
#                                     origin and green in ci, set the version
#                                     in the integration's manifest.json, add
#                                     the release to CHANGELOG.md with
#                                     git-cliff, commit chore(release): vX.Y.Z
#                                     on release/vX.Y.Z, push it, open the PR.
#   (merge the PR on GitHub once its checks pass)
#   scripts/release.sh tag X.Y.Z   2. tag: on main after the merge, check that
#                                     the head is that release and the version
#                                     matches, then create a signed annotated
#                                     tag and push it. release.yml then builds
#                                     the zip and creates the GitHub Release.
#
# The version lives in the integration's manifest.json, which Home Assistant
# and HACS read and which the User-Agent sent to Static is built from.
# pyproject.toml exists for tooling only and its version is never bumped.
# Needs gh, and git-cliff for the prepare step.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

MODE=prepare
if [ "${1:-}" = tag ]; then MODE=tag; shift; fi
VERSION="${1:?usage: $0 [tag] X.Y.Z}"
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-rc\.[0-9]+)?$ ]] || { echo "not a SemVer version: $VERSION" >&2; exit 2; }
TAG="v$VERSION"
BRANCH="release/$TAG"
SUBJECT="chore(release): $TAG"
MANIFEST=custom_components/static_radio/manifest.json

die() { echo "release.sh: $*" >&2; exit 1; }

# ---- preconditions (both modes) ---------------------------------------------
[ "$(git rev-parse --abbrev-ref HEAD)" = main ] || die "not on main"
[ -z "$(git status --porcelain)" ] || die "working tree not clean"
git fetch -q --tags origin main
[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] || die "main is not in sync with origin/main (git pull --ff-only)"
git rev-parse -q --verify "refs/tags/$TAG" >/dev/null && die "tag $TAG already exists"
ci_is_green() {
  local sha conclusion
  sha="$(git rev-parse HEAD)"
  conclusion="$(gh run list --branch main --workflow ci.yml --commit "$sha" --limit 1 --json conclusion --jq '.[0].conclusion' 2>/dev/null || echo unknown)"
  [ "$conclusion" = success ] || die "ci on main at ${sha:0:7} is '${conclusion:-not run yet}', not success"
}

# ---- tag mode: after the release PR is merged -------------------------------
if [ "$MODE" = tag ]; then
  # A squash merge names the PR: "chore(release): vX.Y.Z (#NN)".
  case "$(git log -1 --format=%s)" in
    "$SUBJECT" | "$SUBJECT (#"*) ;;
    *) die "main's head is not the merged '$SUBJECT'" ;;
  esac
  have="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["version"])' "$MANIFEST")"
  [ "$have" = "$VERSION" ] || die "$MANIFEST says $have, not $VERSION"
  ci_is_green
  git tag -s -a "$TAG" -m "$TAG"
  git push origin "$TAG"
  echo "== pushed $TAG; release.yml builds the zip and creates the GitHub Release"
  exit 0
fi

# ---- prepare mode -----------------------------------------------------------
ci_is_green
git ls-remote --exit-code --heads origin "$BRANCH" >/dev/null 2>&1 && die "branch $BRANCH already exists on origin"
if [ -f CHANGELOG.md ] && grep -q "^## \[$VERSION\]" CHANGELOG.md; then die "CHANGELOG.md already has an entry for $VERSION"; fi
command -v git-cliff >/dev/null || die "git-cliff is not on PATH"
command -v gh >/dev/null || die "gh is not on PATH"
git switch -q -c "$BRANCH"

# The version: the manifest's "version" field, changed in place so the rest
# of the file keeps its layout.
python3 - "$MANIFEST" "$VERSION" <<'PY'
import re
import sys

path, version = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as f:
    raw = f.read()
new, n = re.subn(r'("version"\s*:\s*")[^"]*(")', r"\g<1>" + version + r"\2", raw, count=1)
if n != 1:
    sys.exit(f'{path}: no "version" field')
with open(path, "w", encoding="utf-8") as f:
    f.write(new)
PY
echo "$MANIFEST: version $VERSION"

# The changelog, closed with exactly one newline, which the end-of-file hook
# asks for whatever git-cliff ends its output with. A release's entry runs
# from the release before it, its candidates' changes included, so for a
# release only release tags count. release.yml takes its notes the same way.
only=()
case "$VERSION" in *-*) ;; *) only=(--tag-pattern '^v[0-9]+\.[0-9]+\.[0-9]+$') ;; esac
if [ -f CHANGELOG.md ]; then
  git cliff --tag "$TAG" --unreleased ${only[@]+"${only[@]}"} --prepend CHANGELOG.md
else
  git cliff --tag "$TAG" ${only[@]+"${only[@]}"} > CHANGELOG.md
fi
printf '%s\n' "$(cat CHANGELOG.md)" > CHANGELOG.md
echo "CHANGELOG.md: $TAG entry written"

# Stage only what changed in tracked files plus the changelog, never git add -A:
# an untracked local file must not ride along into a release.
git add -u
git add CHANGELOG.md
git commit -q -m "$SUBJECT"
git push -q -u origin "$BRANCH"
gh pr create --base main --head "$BRANCH" --title "$SUBJECT" \
  --body "Release $TAG: version bump and changelog. After this merges with checks green, run \`scripts/release.sh tag $VERSION\` on an up-to-date main."
git switch -q main
echo "== opened the $TAG release PR. Merge it, then: git pull --ff-only && scripts/release.sh tag $VERSION"
