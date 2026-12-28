#!/usr/bin/env bash
# Execute the required commands from the protected controller checkout.
set -euo pipefail
case "${1:-}" in
    check)
        export CARGO_TARGET_DIR="$PWD/target/verify-build/root"
        cargo fmt --all --check
        cargo clippy --locked --workspace --all-targets --all-features -- -D warnings
        cargo test --locked --workspace --all-targets --all-features
        if [[ -n $(git ls-files -- adapter/) ]]; then
            export CARGO_TARGET_DIR="$PWD/target/verify-build/adapter"
            export PATH="${PLUGIN_SDK_NODE%/*}:$PATH"
            cargo check --manifest-path adapter/Cargo.toml --locked --workspace --all-targets
            cargo test --manifest-path adapter/Cargo.toml --locked -p aios-adapter-interop --all-targets
        fi
        ;;
    interop)
        output="$RUNNER_TEMP/kernel-interop"
        export CARGO_TARGET_DIR="$output/verify-build/root"
        export PLUGIN_SDK_TARGET="$output/dylib-build"
        export PLUGIN_SDK_HOME="$output/required-runtime"
        cargo run --locked --bin kernel -- prepare
        python3 -B sdk/interop/tests/dynamic_assembly.py
        echo '==> Two Rust plugins, 1,000 service calls'
        python3 -B sdk/interop/tests/backpressure.py --requests 1000
        ;;
    *)
        echo 'Expected check or interop' >&2
        exit 2
        ;;
esac
