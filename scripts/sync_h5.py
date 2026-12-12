#!/usr/bin/env python3
"""Synchronize the verified release to vg188/h5-release/buct-pan."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

from build_release import ROOT, render_site


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--h5-root", type=Path, required=True)
    parser.add_argument("--release-dir", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    h5 = args.h5_root.resolve(strict=True)
    result = subprocess.run(["git", "-C", str(h5), "remote", "get-url", "origin"],
                            check=True, capture_output=True, text=True)
    remote = result.stdout.strip().removesuffix(".git")
    if remote not in {"https://github.com/vg188/h5-release", "git@github.com:vg188/h5-release"}:
        raise ValueError("Destination must be the vg188/h5-release checkout")
    destination = (h5 / "buct-pan").resolve()
    if destination.parent != h5:
        raise ValueError("Product destination must stay inside the H5 checkout")
    release = args.release_dir.resolve(strict=True)
    metadata = json.loads((release / "release.json").read_text(encoding="utf-8"))
    render_site(ROOT, destination, metadata, release / "buct-pan.zip")
    print(json.dumps({"destination": str(destination), "version": metadata["version"],
                      "sha256": metadata["asset"]["sha256"]}, ensure_ascii=False))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
