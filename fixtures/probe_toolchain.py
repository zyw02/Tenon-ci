"""Optional maintainer probe. Never executed in CI or against repository code."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def probe(verus):
    with tempfile.TemporaryDirectory(prefix="toolchain-reference-") as work:
        env = dict(PATH=os.environ["PATH"], HOME=work, LANG="C", RUSTUP_AUTO_INSTALL="0",
                   RUSTUP_HOME=os.getenv("RUSTUP_HOME", str(Path.home()/".rustup")),
                   RUSTUP_TOOLCHAIN="1.97.1", CARGO_NET_OFFLINE="true")

        def output(*cmd):
            return subprocess.check_output(cmd, env=env, cwd=work, text=True, timeout=30,
                                           stderr=subprocess.DEVNULL).strip()

        rustup = output("rustup", "--version").splitlines()[0]
        usage = output("rustup", "toolchain", "install", "--help")
        flag, = [line.strip() for line in usage.splitlines() if "--component " in line]
        info = output(verus, "--version")
        driver = re.search(r"Toolchain: (\S+)", info)[1]
        if driver.startswith(env["RUSTUP_TOOLCHAIN"]+"-"):
            raise SystemExit("Choose an independent driver for this observation.")
        source = ("use vstd::prelude::*;\n"
                  "verus! { proof fn reference(x: int) ensures x + 1 > x {} }\n")
        Path(work, "reference.rs").write_text(source)
        args = ["--no-cheating", "--crate-type", "lib", "--triggers-mode", "silent", "reference.rs"]
        status = output(verus, *args)
        if "1 verified, 0 errors" not in status:
            raise SystemExit("Reference verification failed.")
        return {"rustup":rustup, "rustup toolchain install --help":flag,
                "verus":re.search(r"Version: (\S+)", info)[1],
                "RUSTUP_TOOLCHAIN":env["RUSTUP_TOOLCHAIN"], "RUSTUP_AUTO_INSTALL":0,
                "installed_driver_toolchain":driver, "verus_args":args,
                "input":"isolated vstd integer proof, no project files", "result":status}


if __name__ == "__main__":
    print(json.dumps(probe(Path(sys.argv[1]).resolve(strict=True)), indent=2))
