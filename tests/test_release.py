#!/usr/bin/env python3
"""Check public release boundaries and reject inconsistent product mirrors."""

import _bootstrap
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

from build_release import ROOT, SKILL_FILES, build_package, render_site


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.source = self.directory / "source"
        self.source.mkdir()
        shutil.copyfile(ROOT / "CHANGELOG.md", self.source / "CHANGELOG.md")
        shutil.copytree(ROOT / "skills", self.source / "skills", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copytree(ROOT / "site", self.source / "site")
        self.output = self.directory / "dist"

    def tearDown(self):
        self.temporary.cleanup()

    def test_package_contains_only_installable_skill_files(self):
        skill = self.source / "skills/buct-pan"
        (skill / "session.dpapi").write_text("must-not-publish", encoding="utf-8")
        (skill / ".env").write_text("SECRET=must-not-publish", encoding="utf-8")
        (skill / "profile").mkdir()
        (skill / "profile/Local State").write_text("must-not-publish", encoding="utf-8")
        build_package(self.source, self.output)
        with zipfile.ZipFile(self.output / "buct-pan.zip") as package:
            self.assertEqual(set(package.namelist()), {"buct-pan/" + name for name in SKILL_FILES})
            for name in SKILL_FILES:
                self.assertEqual(package.read("buct-pan/" + name), (skill / name).read_bytes())
            self.assertFalse(any(b"must-not-publish" in package.read(name) for name in package.namelist()))
            self.assertFalse(any(Path(name).name.startswith("test_") for name in package.namelist()))

    def test_archive_is_reproducible_with_same_inputs(self):
        first = build_package(self.source, self.output)
        second = build_package(self.source, self.directory / "other")
        self.assertEqual(first, second)
        self.assertEqual((self.output / "buct-pan.zip").read_bytes(), (self.directory / "other/buct-pan.zip").read_bytes())

    def test_metadata_and_checksum_describe_actual_package(self):
        metadata = build_package(self.source, self.output)
        archive = self.output / "buct-pan.zip"
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(metadata["asset"], {"file": "buct-pan.zip", "bytes": archive.stat().st_size, "sha256": digest})
        self.assertEqual(json.loads((self.output / "release.json").read_text(encoding="utf-8")), metadata)
        self.assertEqual((self.output / "SHA256SUMS.txt").read_text(encoding="utf-8"), digest + "  buct-pan.zip\n")

    def test_tag_mismatch_is_rejected_before_creating_package(self):
        with self.assertRaisesRegex(ValueError, "tag does not match"):
            build_package(self.source, self.output, tag="v999.0.0")
        self.assertFalse(self.output.exists())

    def test_changelog_must_include_the_current_version(self):
        (self.source / "skills/buct-pan/VERSION").write_text("999.0.0\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "CHANGELOG"):
            build_package(self.source, self.output)

    def test_missing_skill_file_is_rejected(self):
        (self.source / "skills/buct-pan/references/auth.md").unlink()
        with self.assertRaisesRegex(ValueError, "Missing"):
            build_package(self.source, self.output)

    def test_rendered_site_contains_verified_package_and_version(self):
        metadata = build_package(self.source, self.output)
        destination = self.directory / "h5/buct-pan"
        render_site(self.source, destination, metadata, self.output / "buct-pan.zip")
        html = (destination / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("__VERSION__", html)
        self.assertNotIn("__SHA256__", html)
        self.assertNotIn("__PACKAGE_SIZE__", html)
        self.assertIn("v" + metadata["version"], html)
        self.assertIn(metadata["asset"]["sha256"], html)
        self.assertEqual((destination / "downloads/buct-pan.zip").read_bytes(), (self.output / "buct-pan.zip").read_bytes())
        self.assertEqual(json.loads((destination / "release.json").read_text(encoding="utf-8")), metadata)
        for name in ("site.css", "site.js", "assets/cli-preview.png"):
            self.assertEqual((destination / name).read_bytes(), (self.source / "site" / name).read_bytes())

    def test_corrupted_package_is_rejected_before_site_mutation(self):
        metadata = build_package(self.source, self.output)
        archive = self.output / "buct-pan.zip"
        with archive.open("ab") as stream:
            stream.write(b"corrupted")
        destination = self.directory / "h5/buct-pan"
        with self.assertRaisesRegex(ValueError, "does not match"):
            render_site(self.source, destination, metadata, archive)
        self.assertFalse(destination.exists())

    def test_different_version_is_rejected_before_site_mutation(self):
        metadata = build_package(self.source, self.output)
        metadata["version"] = "999.0.0"
        destination = self.directory / "h5/buct-pan"
        with self.assertRaisesRegex(ValueError, "different versions"):
            render_site(self.source, destination, metadata, self.output / "buct-pan.zip")
        self.assertFalse(destination.exists())

    def test_zip_and_source_directory_run_independently_with_the_release_version(self):
        skill = self.source / "skills/buct-pan"
        (skill / "VERSION").write_text("1.2.3\n", encoding="utf-8", newline="\n")
        changelog = self.source / "CHANGELOG.md"
        changelog.write_text("## [1.2.3] - 2026-12-13\n\n- Fixture release.\n\n" + changelog.read_text(encoding="utf-8"),
                             encoding="utf-8", newline="\n")
        metadata = build_package(self.source, self.output)
        extracted = self.directory / "extracted"
        with zipfile.ZipFile(self.output / "buct-pan.zip") as package:
            package.extractall(extracted)
        copied = self.directory / "directory-install/buct-pan"
        shutil.copytree(skill, copied)
        outside = self.directory / "outside"
        outside.mkdir()
        for installed in (extracted / "buct-pan", copied):
            with self.subTest(installation=installed.parent.name):
                command = [sys.executable, "-B", str(installed / "scripts/pan.py")]
                version = subprocess.run(command + ["--version"], cwd=outside, check=True,
                                         capture_output=True, encoding="utf-8", timeout=20)
                self.assertEqual(version.stdout.strip(), "buct-pan v" + metadata["version"])
                catalog = subprocess.run(command + ["api-catalog"], cwd=outside, check=True,
                                         capture_output=True, encoding="utf-8", timeout=20)
                result = json.loads(catalog.stdout)
                self.assertGreater(result["total"], 0)
                self.assertEqual(sum(result["counts"].values()), result["total"])

    def test_missing_reference_stops_before_creating_an_archive(self):
        entry = self.source / "skills/buct-pan/SKILL.md"
        entry.write_text(entry.read_text(encoding="utf-8") + "\n[Missing](references/absent.md)\n", encoding="utf-8", newline="\n")
        with self.assertRaisesRegex(ValueError, "Missing packaged reference"):
            build_package(self.source, self.output)
        self.assertFalse(self.output.exists())

    def test_reference_outside_the_skill_is_rejected(self):
        entry = self.source / "skills/buct-pan/SKILL.md"
        entry.write_text(entry.read_text(encoding="utf-8") + "\n[Outside](../../private.txt)\n", encoding="utf-8", newline="\n")
        with self.assertRaisesRegex(ValueError, "leaves skill directory"):
            build_package(self.source, self.output)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
