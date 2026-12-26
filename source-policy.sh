#!/usr/bin/env bash
# Run before executing any project code. Keep the trusted dispatcher separate.
set -euo pipefail
control=$(cd -- "$(dirname -- "$0")" && pwd -P)
for name in verify verification/suites.sh; do
    [[ -f $name && ! -L $name && ! -L verification ]]
    grep -Fxq -- "$(sha256sum "$name")" "$control/entrypoints.sha256" || {
        echo "Unapproved verification entry point: $name" >&2
        exit 1
    }
done
[[ -x verify ]]
# The pre-migration published baseline can be checked during cutover. A new PR
# must always deliver a platform-neutral tree, including the removal PR itself.
if [[ $MODE == main && -f .github/workflows/ci.yml ]] &&
    [[ $(sha256sum .github/workflows/ci.yml) == '197e603e90258dc018d8041c3bdf7eb55ba0fec08ace5aef7f45732a0c43ec22  .github/workflows/ci.yml' ]]; then
    echo "Verifying pre-migration main"
    exit 0
fi
git ls-files -z > "$RUNNER_TEMP/paths"
while IFS= read -r -d '' name; do
    case "/$name/" in
        */.github/*|*/.gitea/*|*/.gitlab-ci.yml/*|*/.gitlab/*|*/.forgejo/*)
            echo 'Keep platform workflow files in the CI repository' >&2
            exit 1 ;;
    esac
done < "$RUNNER_TEMP/paths"
status=0
git grep --cached -IlEi '(git\.xiling\.dev|zyw02/(Tenon|aios-kernel)|\.github/workflows|\.gitea/|github[ _-]actions|\bgitea\b|GITHUB_[A-Z_]+|RUNNER_TEMP|tenon/(github-ci|review|kernel))' -- > "$RUNNER_TEMP/refs" || status=$?
if [[ $status != 1 ]]; then
    echo 'Source scan failed or found a platform dependency. Check these source paths:' >&2
    cat "$RUNNER_TEMP/refs" >&2
    exit 1
fi
