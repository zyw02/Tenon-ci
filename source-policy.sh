#!/usr/bin/env bash
# Run before executing any project code. Keep the trusted dispatcher separate.
set -euo pipefail
# Validate the entry points as files. Contributors can update their contents.
for name in verify verification/suites.sh verification/check_layout.py; do
    [[ -f $name && ! -L $name && ! -L verification ]]
done
[[ -x verify ]]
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
