# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the Rez Project

"""Test executable lookup and package metadata on Windows WinFsp mounts."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from rez.serialise import FileFormat, file_cache, load_from_file, open_file_for_write
from rez.utils.which import which


@unittest.skipUnless(sys.platform == "win32", "WinFsp is a Windows filesystem")
class TestWinFsp(unittest.TestCase):
    def test_which_continues_past_missing_mounted_executable(self):
        with tempfile.TemporaryDirectory() as root:
            mount = Path(root, "mount")
            mount.mkdir()
            executable = Path(root, "tool.exe")
            executable.touch()
            native_realpath = os.path.realpath

            def realpath(path):
                if Path(path) == mount / "tool":
                    raise OSError(0, "Unrecognized volume", str(path), 1005)
                return native_realpath(path)

            search_path = os.pathsep.join((str(mount), root))
            with patch("os.path.realpath", side_effect=realpath):
                self.assertEqual(Path(which("tool", path=search_path)), executable)

    def test_which_finds_mounted_executable_with_and_without_extension(self):
        with tempfile.TemporaryDirectory() as root:
            executable = Path(root, "tool.exe")
            executable.touch()
            with patch("os.path.realpath", side_effect=OSError(0, "Unrecognized volume", None, 1005)):
                for name in ("tool", "tool.exe"):
                    with self.subTest(name=name):
                        self.assertEqual(Path(which(os.path.join(root, name))), executable)

    def test_metadata_write_and_cached_read_on_mount(self):
        with tempfile.TemporaryDirectory() as root:
            metadata = Path(root, "Package.txt")
            cache_key = str(metadata)
            self.addCleanup(file_cache.pop, cache_key, None)
            with patch("os.path.realpath", side_effect=OSError(0, "Unrecognized volume", None, 1005)):
                with open_file_for_write(str(metadata)) as stream:
                    stream.write("published")
                self.assertEqual(metadata.read_text(), "published")
                metadata.unlink()
                self.assertEqual(load_from_file(str(metadata), FileFormat.txt), "published")

    def test_metadata_write_preserves_other_realpath_failures(self):
        with tempfile.TemporaryDirectory() as root:
            for path, code in ((os.path.join(root, "pkg.py"), 5),
                               (os.path.join(root, "missing", "pkg.py"), 1005),
                               ("relative.py", 1005)):
                with self.subTest(path=path, code=code):
                    error = OSError(0, "Cannot resolve path", path, code)
                    with patch("os.path.realpath", side_effect=error), self.assertRaises(OSError) as caught:
                        with open_file_for_write(path) as stream:
                            stream.write("package")
                    self.assertIs(caught.exception, error)
