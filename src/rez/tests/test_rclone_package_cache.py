# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the Rez Project

"""Test direct rclone package caching."""

import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from rez.exceptions import PackageCacheError
from rez.package_cache import PackageCache
from rez.packages import get_package
from rez.tests.util import TestBase


class TestRclonePackageCache(TestBase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name)
        mount = self.work / "mount"
        self.root = mount / "external/Versioned/3.0"
        self.root.mkdir(parents=True)
        self.source = self.work / "bucket/packages/external/Versioned/3.0"
        self.source.mkdir(parents=True)
        config_file = self.work / "rclone.conf"
        config_file.write_text("[reader]\ntype = alias\nremote = %s\n" % self.work.as_posix())
        self.route = dict(mount=str(mount), remote="reader:bucket/packages",
                             executable=shutil.which("rclone") or str(self.work / "rclone"),
                             config_file=str(config_file), aws_profile="reader", aws_region="us-west-2")
        self.update_settings({
            "packages_path": [self.data_path("packages", "py_packages")],
            "package_cache_space_buffer": 0,
            "package_cache_used_threshold": 100,
            "package_cache_rclone": self.route,
        })
        self.variant = next(get_package("versioned", "3.0").iter_variants())
        variant_root = patch.object(type(self.variant), "root", str(self.root))
        variant_root.start()
        self.addCleanup(variant_root.stop)
        (self.work / "cache").mkdir()
        self.cache = PackageCache(str(self.work / "cache"))
        self.cache._COPYING_TIME_INC = 0.01

    @unittest.skipUnless(shutil.which("rclone"), "requires rclone")
    def test_copy_directly_into_the_variant_cache(self):
        (self.source / "empty").mkdir()
        (self.source / "scene：素材.txt").write_bytes(b"payload")
        # A desktop's rclone filters and backend overrides must not affect Rez.
        with patch.dict(os.environ, {"RCLONE_EXCLUDE": "*", "RCLONE_CONFIG_READER_TYPE": "invalid"}):
            root, status = self.cache.add_variant(self.variant, force=True)
        self.assertEqual(status, self.cache.VARIANT_CREATED)
        self.assertTrue((Path(root) / "empty").is_dir())
        self.assertEqual((Path(root) / "scene：素材.txt").read_bytes(), b"payload")
        self.assertEqual(self.cache.add_variant(self.variant, force=True), (root, self.cache.VARIANT_FOUND))
        self.assertEqual(self.cache.get_variant_size(1000000, str(self.root)), 7)

    @unittest.skipUnless(shutil.which("rclone"), "requires rclone")
    def test_missing_prefix_does_not_publish_a_cache_hit(self):
        self.source.rmdir()
        with self.assertRaises(PackageCacheError):
            self.cache.add_variant(self.variant, force=True)
        self.assertIsNone(self.cache.get_cached_root(self.variant))

    @unittest.skipUnless(shutil.which("rclone"), "requires rclone")
    def test_explicit_empty_variant_is_available(self):
        root, status = self.cache.add_variant(self.variant, force=True)
        self.assertEqual(status, self.cache.VARIANT_CREATED)
        self.assertEqual(list(Path(root).iterdir()), [])

    def test_failure_during_transfer_leaves_partial_payload_unavailable(self):
        from rez.utils.rclone_package_payload import RclonePackagePayload
        listing = [{"Path": "file.txt", "IsDir": False, "Size": 10}]
        self.route["executable"] = str(self.work / "missing-executable")
        self.update_settings({"package_cache_rclone": self.route})
        with patch.object(RclonePackagePayload, "_list", return_value=listing), self.assertRaises(PackageCacheError):
            self.cache.add_variant(self.variant, force=True)
        self.assertIsNone(self.cache.get_cached_root(self.variant))

    @unittest.skipUnless(os.name == "nt", "requires Windows drive semantics")
    def test_mapped_drive_and_unc_preserve_case_and_exclude_other_shares(self):
        from rez.utils.rclone_package_payload import RclonePackagePayload
        self.route["mount"] = r"\\fileserver\reader\packages"
        with patch("rez.utils.rclone_package_payload._network_share", return_value=r"\\fileserver\reader"):
            payload = RclonePackagePayload.from_root("s:/packages/external/Versioned/3.0", self.route)
            self.assertEqual(payload.remote, "reader:bucket/packages/external/Versioned/3.0")
        with patch("rez.utils.rclone_package_payload._network_share", return_value=r"\\other\share"):
            self.assertIsNone(RclonePackagePayload.from_root("S:/packages/external/V", self.route))
        for other in (r"\\other\reader\packages\external\V", r"\\fileserver\reader\packages-copy\V"):
            self.assertIsNone(RclonePackagePayload.from_root(other, self.route))
        with self.assertRaises(PackageCacheError):
            RclonePackagePayload.from_root(r"\\fileserver\reader\packages\..\other", self.route)

    def test_unsafe_listings_do_not_create_files(self):
        from rez.utils.rclone_package_payload import RclonePackagePayload
        payload = RclonePackagePayload("reader:fixture", self.route)
        for names in (["../escape"], ["a\\b"], ["data:stream"], ["PRN.txt"],
                      ["trailing."], ["a", "A"], ["missing/parent/file"]):
            with self.subTest(names=names):
                listing = [{"Path": name, "IsDir": False, "Size": 1} for name in names]
                with patch.object(payload, "_list", return_value=listing), self.assertRaises(PackageCacheError):
                    payload.copytree(str(self.work / "new"))
                self.assertFalse((self.work / "new").exists())
