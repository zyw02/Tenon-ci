#!/usr/bin/env bash
# Run from a fresh directory. Only use public refs and the pinned source repository.
set -euo pipefail
[[ $BASE =~ ^[a-f0-9]{40}$ && $HEAD_SHA =~ ^[a-f0-9]{40}$ ]]
if [[ $MODE == review ]]; then
  # A review uses the same merge projection as CI, in a bare object database.
  git init -q --bare
else
  git init -q
fi
git config core.hooksPath /dev/null
git config fetch.fsckObjects true
if [[ $MODE == main ]]; then
  [[ $PR == 0 && $BASE == "$HEAD_SHA" && -z $PLAN && -z $PROOF ]]
  git -c protocol.version=2 fetch -q --no-tags https://git.xiling.dev/Tenon/kernel.git refs/heads/main:refs/ci/base
  git merge-base --is-ancestor "$BASE" refs/ci/base
  git -c advice.detachedHead=false checkout -q --detach "$BASE"
  echo "Verified published kernel revision $BASE"
  exit 0
fi
[[ ( $MODE == ci || $MODE == review ) && $PR =~ ^[1-9][0-9]{0,8}$ && $BASE != "$HEAD_SHA" ]]
refs=("refs/heads/main:refs/ci/base" "refs/pull/$PR/head:refs/ci/pr")
if [[ -n $PLAN || -n $PROOF ]]; then
  [[ $PROOF =~ ^[a-f0-9]{64}$ && $(printf %s "$PLAN" | sha256sum) == "$PROOF  -" ]]
  [[ $PLAN =~ ^([1-9][0-9]{0,8}:[a-f0-9]{40},){0,6}[1-9][0-9]{0,8}:[a-f0-9]{40}\|[a-f0-9]{40}\|[a-f0-9]{40}$ ]]
  IFS='|' read -r prefix before after <<< "$PLAN"
  IFS=',' read -ra entries <<< "$prefix"
  [[ $before != "$after" ]]
  declare -A seen=()
  for entry in "${entries[@]}"; do
    n=${entry%:*}
    [[ $n != "$PR" && ! ${seen[$n]+present} ]]
    seen[$n]=1
    refs+=("refs/pull/$n/head:refs/ci/p$n")
  done
fi
git -c protocol.version=2 fetch -q --no-tags https://git.xiling.dev/Tenon/kernel.git "${refs[@]}"
if [[ -z $PLAN ]]; then
  test "$(git rev-parse refs/ci/base)" = "$BASE"
  test "$(git rev-parse refs/ci/pr)" = "$HEAD_SHA"
  git merge-base --is-ancestor "$BASE" "$HEAD_SHA"
  previous=$BASE
  candidate=$HEAD_SHA
else
  # A predecessor may already have merged between dispatch and runner allocation.
  git merge-base --is-ancestor "$BASE" refs/ci/base
  export GIT_AUTHOR_DATE=2000-01-01T00:00:00Z GIT_COMMITTER_DATE=2000-01-01T00:00:00Z
  candidate=$BASE
  combine() {
    local source=$1 tree
    if git merge-base --is-ancestor "$candidate" "$source"; then
      candidate=$source
    else
      tree=$(git merge-tree --write-tree --no-messages "$source" "$candidate")
      [[ $tree =~ ^[a-f0-9]{40}$ ]]
      candidate=$(git -c user.name=Queue -c user.email=queue@invalid.example commit-tree "$tree" -p "$source" -p "$candidate" -m 'Local merge candidate')
    fi
  }
  verify_source() {
    local original=$1 ref=$2 prior=$candidate first second extra
    git merge-base --is-ancestor "$original" "$ref"
    combine "$original"
    if [[ $(git rev-parse "$ref") != "$original" ]]; then
      # A delayed runner may see a source branch already updated by Gitea.
      # Only accept the expected two-parent refresh with matching source trees.
      read -r first second extra <<< "$(git show -s --format=%P "$ref")"
      [[ $first == "$original" && -n $second && -z $extra ]]
      git merge-base --is-ancestor "$second" refs/ci/base
      [[ $(git rev-parse "$second^{tree}") == "$(git rev-parse "$prior^{tree}")" ]]
      [[ $(git rev-parse "$ref^{tree}") == "$(git rev-parse "$candidate^{tree}")" ]]
    fi
  }
  for entry in "${entries[@]}"; do
    n=${entry%:*}
    verify_source "${entry#*:}" "refs/ci/p$n"
  done
  test "$(git rev-parse "$candidate^{tree}")" = "$before"
  previous=$candidate
  verify_source "$HEAD_SHA" refs/ci/pr
  test "$(git rev-parse "$candidate^{tree}")" = "$after"
  echo "Verified queue predecessors $prefix, source trees $before -> $after"
fi
if [[ $MODE == review ]]; then
  test "$(git rev-parse --is-bare-repository)" = true
  git update-ref refs/ci/review-base "$previous"
  git update-ref refs/ci/review-head "$candidate"
  exit 0
fi
git -c advice.detachedHead=false checkout -q --detach "$candidate"
echo "Tested Gitea PR #$PR on $BASE at $(git rev-parse HEAD), tree $(git rev-parse 'HEAD^{tree}')"
