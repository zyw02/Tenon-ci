#!/usr/bin/env bash
# Run before executing any project code. Keep the trusted dispatcher separate.
set -euo pipefail
control=$(cd -- "$(dirname -- "$0")" && pwd -P)
for name in verify verification/suites.sh verification/check_layout.py; do
    [[ -f $name && ! -L $name && ! -L verification ]]
done
# During a transition both complete revisions are valid, never a mix of their scripts.
actual=$(sha256sum verify verification/suites.sh verification/check_layout.py | paste - - -)
paste - - - < "$control/entrypoints.sha256" | grep -Fxq -- "$actual" || {
    echo 'Unapproved verification entry points' >&2
    exit 1
}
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

# Only the previously approved launcher decides whether this revision supports
# contract checks. A missing or mixed-in dispatcher must not downgrade the job.
contracts=false
files=(verification/{acceptance,contracts}.py verification/contracts.toml verification/evidence.py)
if grep -Fq 'verification/acceptance.py' verify; then
    for file in "${files[@]}"; do
        [[ -f $file && ! -L $file ]]
    done
    # Accept a complete approved revision during a verifier upgrade, never a mixture.
    actual=$(sha256sum verify verification/suites.sh verification/check_layout.py \
             "${files[@]}" | paste - - - - - - -)
    paste - - - - - - - < "$control/contracts.sha256" | grep -Fxq -- "$actual" || {
        echo 'Unapproved contract verification entry points' >&2
        exit 1
    }
    contracts=true
else
    for file in "${files[@]}"; do
        [[ ! -e $file && ! -L $file ]] || { echo "Mixed contract dispatcher: $file" >&2; exit 1; }
    done
    # An old group is valid only while the pinned base is also pre-transition.
    if [[ -n ${BASE:-} ]]; then
        [[ $BASE =~ ^[a-f0-9]{40}$ ]]
        git cat-file -e "$BASE^{commit}"
        if git cat-file -e "$BASE:verification/acceptance.py" 2>/dev/null; then
            echo 'Contract checks cannot be removed from a candidate' >&2
            exit 1
        fi
    fi
fi
if [[ -n ${GITHUB_OUTPUT:-} ]]; then
    echo "contracts=$contracts" >> "$GITHUB_OUTPUT"
fi
