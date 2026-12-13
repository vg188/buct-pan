#!/usr/bin/env python3
"""Build a credential-free skill package and its static product site."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
from pathlib import Path
import posixpath
import re
import shutil
import sys
import zipfile
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "https://github.com/vg188/buct-pan"
HOMEPAGE = "https://h.yourba.top/buct-pan/"
SKILL_FILES = (
    "VERSION", "SKILL.md", "agents/openai.yaml", "requirements-auth.txt", "scripts/pan.py", "scripts/runtime.py",
    "scripts/transfers.py", "scripts/parallel_io.py", "scripts/transport.py", "references/commands.md", "references/transfers.md",
    "references/auth.md", "references/api.md", "references/live-check.md", "references/endpoints.json",
)
SITE_FILES = ("index.html", "site.css", "site.js", "assets/cli-preview.png")


def version_and_notes(source):
    version = (source / "skills/buct-pan/VERSION").read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", version):
        raise ValueError("VERSION must contain a semantic version")
    changelog = (source / "CHANGELOG.md").read_text(encoding="utf-8")
    section = re.search(r"^## \[" + re.escape(version) + r"\] - (\d{4}-\d{2}-\d{2})\s*$", changelog, re.M)
    if not section:
        raise ValueError("CHANGELOG.md must contain this version and its release date")
    remainder = changelog[section.end():]
    notes = re.split(r"^## ", remainder, maxsplit=1, flags=re.M)[0].strip()
    return version, section.group(1), notes


def validate_packaged_references(contents):
    """Reject links to absent resources before producing an installable archive."""
    for relative, data in contents.items():
        if not relative.endswith(".md"):
            continue
        text = re.sub(r"(?ms)^```.*?^```[^\n]*\n?", "", data.decode("utf-8"))
        for raw in re.findall(r"!?\[[^\]\n]*\]\(([^)\n]+)\)", text):
            target = raw.strip().split(maxsplit=1)[0].strip("<>")
            parsed = urlsplit(target)
            if parsed.scheme in {"http", "https", "mailto"} or not parsed.path:
                continue
            target = unquote(parsed.path)
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(relative), target))
            if parsed.scheme or resolved.startswith(("/", "../")) or resolved == "..":
                raise ValueError("Packaged reference leaves skill directory: " + relative + " -> " + target)
            if resolved not in contents:
                raise ValueError("Missing packaged reference: " + relative + " -> " + target)


def build_package(source=ROOT, output=None, *, tag=None):
    source = Path(source).resolve()
    output = Path(output).resolve() if output else source / "dist"
    version, release_date, notes = version_and_notes(source)
    if tag is not None and tag != "v" + version:
        raise ValueError("Release tag does not match VERSION")
    skill = source / "skills/buct-pan"
    front = (skill / "SKILL.md").read_text(encoding="utf-8")
    if not front.startswith("---\n") or not re.search(r"^name: buct-pan\s*$", front.split("---", 2)[1], re.M):
        raise ValueError("Skill frontmatter is missing or has the wrong name")
    for relative in SKILL_FILES:
        path = skill / relative
        if not path.is_file() or path.is_symlink():
            raise ValueError("Missing or unsupported skill file: " + relative)
    contents = {relative: (skill / relative).read_bytes() for relative in SKILL_FILES}
    validate_packaged_references(contents)
    output.mkdir(parents=True, exist_ok=True)
    archive = output / "buct-pan.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as package:
        for relative in SKILL_FILES:
            info = zipfile.ZipInfo("buct-pan/" + relative, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            package.writestr(info, contents[relative], compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    metadata = {
        "schema": 1, "version": version, "tag": "v" + version, "publishedAt": release_date,
        "repository": REPOSITORY, "homepage": HOMEPAGE,
        "asset": {"file": "buct-pan.zip", "bytes": archive.stat().st_size, "sha256": digest},
    }
    (output / "release.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (output / "SHA256SUMS.txt").write_text(digest + "  buct-pan.zip\n", encoding="utf-8")
    (output / "release-notes.md").write_text(notes + "\n\n产品页：" + HOMEPAGE + "\n", encoding="utf-8")
    return metadata


def render_site(source, destination, metadata, archive):
    source, destination, archive = Path(source).resolve(), Path(destination).resolve(), Path(archive).resolve()
    asset = metadata.get("asset", {})
    if (asset.get("file") != "buct-pan.zip" or
        hashlib.sha256(archive.read_bytes()).hexdigest() != asset.get("sha256") or
        archive.stat().st_size != asset.get("bytes")):
        raise ValueError("Release package does not match its metadata")
    version, _, _ = version_and_notes(source)
    if metadata.get("version") != version or metadata.get("tag") != "v" + version:
        raise ValueError("Site source and release metadata have different versions")
    substitutions = {
        "__VERSION__": html.escape(version), "__PACKAGE_SIZE__": f"{asset['bytes'] / 1024:.1f} KiB",
        "__SHA256__": html.escape(asset["sha256"]),
    }
    for relative in SITE_FILES:
        original, target = source / "site" / relative, destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if relative == "index.html":
            page = original.read_text(encoding="utf-8")
            for marker, value in substitutions.items():
                page = page.replace(marker, value)
            target.write_text(page, encoding="utf-8")
        else:
            shutil.copyfile(original, target)
    (destination / "release.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    downloads = destination / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(archive, downloads / "buct-pan.zip")
    (downloads / "SHA256SUMS.txt").write_text(asset["sha256"] + "  buct-pan.zip\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--tag", help="Require a tag matching VERSION when publishing")
    args = parser.parse_args()
    metadata = build_package(ROOT, args.output, tag=args.tag)
    render_site(ROOT, args.output / "site", metadata, args.output / "buct-pan.zip")
    print(json.dumps(metadata, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
