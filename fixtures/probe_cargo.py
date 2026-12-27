"""Regenerate the reference observations with the controller's Cargo. No PR input."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
TARGET = "x86_64-unknown-linux-gnu"


def probe():
    setup = (HERE.parent / "setup.sh").read_text()
    version = re.search(r"^export RUSTUP_TOOLCHAIN=([0-9.]+)$", setup, re.M)[1]
    cargo = Path(subprocess.check_output(
        ["rustup", "which", "--toolchain", version, "cargo"], text=True).strip())
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = dict(PATH=f"{cargo.parent}:/usr/bin:/bin", HOME=tmp, LANG="C",
                   CARGO_HOME=str(root/"home"), CARGO_NET_OFFLINE="true")
        info = subprocess.check_output([cargo, "-Vv"], env=env, cwd=tmp, text=True)
        if not info.startswith(f"cargo {version} ") or f"host: {TARGET}" not in info:
            raise SystemExit("Use the Linux x86_64 Cargo toolchain pinned in setup.sh")
        (root/"src").mkdir()
        (root/"Cargo.toml").write_text(
            '[package]\nname="reference"\nversion="0.1.0"\nedition="2024"\n[workspace]\n')
        args = ["rustc", "--offline", "--lib", "--release", "--target", TARGET]
        results = []
        for kind, flags in (("success", []), ("success", ["--crate-type=dylib"]),
                            ("compile_error!", ["--crate-type=dylib"])):
            source = 'compile_error!("fixture_marker");' if kind != "success" else 'pub fn sample() {}'
            (root/"src/lib.rs").write_text(source+"\n")
            for mode in (["json","json-render-diagnostics"] if kind != "success"
                         else ["json-render-diagnostics"]):
                argv = args + flags + ["--message-format="+mode, "--", "-C", "panic=unwind"]
                p = subprocess.run([cargo,*argv], cwd=tmp, env=env, text=True,
                                   capture_output=True, timeout=45)
                if (p.returncode == 0) != (kind == "success"):
                    raise SystemExit("Unexpected Cargo exit status")
                rows = [json.loads(line) for line in p.stdout.splitlines()]
                if not rows or rows[-1]["reason"] != "build-finished":
                    raise SystemExit("Missing Cargo output")
                result = dict(source=kind, cargo_args=argv)
                if p.returncode:
                    result.update(error_in_stdout_json="fixture_marker" in p.stdout,
                                  error_in_stderr="fixture_marker" in p.stderr)
                    if result["error_in_stdout_json"] == result["error_in_stderr"]:
                        raise SystemExit("Inconclusive diagnostic placement")
                else:
                    artifact, = [row for row in rows if row["reason"]=="compiler-artifact"]
                    result.update(crate_types=artifact["target"]["crate_types"],
                                  file_extensions=sorted({Path(f).suffix for f in artifact["filenames"]}))
                results.append(result)
    return dict(cargo=version, target=TARGET, manifest_crate_type="unspecified",
                project="isolated 2024 edition library, no dependencies", observations=results)


if __name__=="__main__":
    print(json.dumps(probe(),indent=2))
