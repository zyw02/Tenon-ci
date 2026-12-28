"""Read the exact stable Rust channel from the verified kernel tree."""

import re
import subprocess
import sys
import tomllib

MANIFEST = "rust-toolchain.toml"


def channel_from_toml(source):
    toolchain = tomllib.loads(source).get("toolchain")
    channel = toolchain.get("channel") if isinstance(toolchain, dict) else None
    if not isinstance(channel, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", channel):
        raise ValueError("rust-toolchain.toml must declare an exact Rust version")
    return channel


def channel_from_checkout(path):
    git = ["git", "-C", path]
    entry = subprocess.check_output([*git, "ls-tree", "HEAD", "--", MANIFEST], text=True).split()
    if len(entry) != 4 or entry[0] not in ("100644", "100755") or entry[1] != "blob":
        raise ValueError("missing regular rust-toolchain.toml in the verified kernel tree")
    source = subprocess.check_output([*git, "cat-file", "blob", entry[2]], encoding="utf-8")
    return channel_from_toml(source)


if __name__ == "__main__":
    try:
        print(channel_from_checkout(sys.argv[1]))
    except (ValueError, subprocess.CalledProcessError):
        sys.exit("Cannot select an exact Rust version from the verified kernel rust-toolchain.toml")
