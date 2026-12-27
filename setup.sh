#!/usr/bin/env bash
# Prepare pinned tools outside the candidate, without invoking its code.
set -euo pipefail
export RUSTUP_TOOLCHAIN=1.98.1
rustup toolchain install "$RUSTUP_TOOLCHAIN" --profile minimal --component rustfmt --component clippy
echo "RUSTUP_TOOLCHAIN=$RUSTUP_TOOLCHAIN" >> "$GITHUB_ENV"
case "$1" in
    check|interop|merge)
        node_bin=$(npm exec --yes --package=node@24.22.3 -- node -p process.execPath)
        [[ $("$node_bin" --version) == v24.22.3 ]]
        echo "PLUGIN_SDK_NODE=$node_bin" >> "$GITHUB_ENV"
        ;;
    pr|formal) ;;
    *) exit 2 ;;
esac
if [[ $1 == check || $1 == interop ]]; then exit 0; fi

work=$(mktemp -d "$RUNNER_TEMP/tools.XXXXXXXX")
cd "$work"
version=0.2026.10.04.426d8b0
curl -fsSL --retry 3 --proto '=https' \
    "https://github.com/verus-lang/verus/releases/download/release/$version/verus-$version-x86-linux.zip" \
    --output verus.zip
echo '624018662868563a7bec0dd07be5e4dd0c3d61124b4b55105765884bf2d4d1a0  verus.zip' | sha256sum --check
for entry in verus rust_verify z3 libverus_builtin.rlib libverus_builtin_macros.so \
        libverus_state_machines_macros.so libvstd.rlib vstd.vir version.json; do
    unzip -q verus.zip "verus-x86-linux/$entry"
done
echo "AIOS_VERUS=$work/verus-x86-linux/verus" >> "$GITHUB_ENV"
if [[ $1 == pr ]]; then exit 0; fi

curl -fsSL --retry 3 --proto '=https' \
    https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar --output tla2tools.jar
echo '936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88  tla2tools.jar' | sha256sum --check
echo "AIOS_TLA_JAR=$work/tla2tools.jar" >> "$GITHUB_ENV"
"${JAVA_HOME_17_X64:?}/bin/java" -version 2>&1 | grep -E 'version "17[.]'
echo "$JAVA_HOME_17_X64/bin" >> "$GITHUB_PATH"
