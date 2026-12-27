#!/usr/bin/env bash
# Prepare the matching toolchain on an ephemeral runner outside the kernel tree.
set -euo pipefail
export RUSTUP_TOOLCHAIN=1.98.1
rustup toolchain install "$RUSTUP_TOOLCHAIN" --profile minimal --component rustfmt --component clippy
echo "RUSTUP_TOOLCHAIN=$RUSTUP_TOOLCHAIN" >> "$GITHUB_ENV"
case "$1" in
    check|interop)
        node_bin=$(npm exec --yes --package=node@24.22.3 -- node -p process.execPath)
        [[ $("$node_bin" --version) == v24.22.3 ]]
        echo "PLUGIN_SDK_NODE=$node_bin" >> "$GITHUB_ENV"
        ;;
    *) exit 2 ;;
esac
