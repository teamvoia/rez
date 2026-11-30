# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the Rez Project

"""Read package payloads from a mounted repository's configured rclone remote."""

import json
import os
from pathlib import Path
import re
import subprocess

from rez.exceptions import PackageCacheError


def _check_component(name):
    if (not name or name.endswith((" ", ".")) or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or len(name.encode("utf-16-le")) > 510
            or re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]",
                            name.split(".", 1)[0].rstrip(" "), re.IGNORECASE)):
        raise PackageCacheError("Invalid Windows package path component: %r" % name)


def _network_share(drive):
    # WinFsp can provide a UNC mapping without supporting volume operations
    # used by realpath. Query Windows' network redirector for the mapping.
    import ctypes
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.c_uint32(len(buffer))
    status = ctypes.windll.mpr.WNetGetConnectionW(drive, buffer, ctypes.byref(length))
    return buffer.value if status == 0 else None


class RclonePackagePayload:
    def __init__(self, remote, settings):
        self.remote = remote
        self.settings = settings

    @classmethod
    def from_root(cls, root, settings):
        """Recognize a variant beneath the configured mount, including drive aliases."""
        if not settings or not root:
            return None
        mount = Path(settings["mount"])
        path = Path(root)
        if not mount.is_absolute():
            raise PackageCacheError("package_cache_rclone mount must be an absolute path")
        if not path.is_absolute():
            return None
        if os.name == "nt" and mount.drive.startswith("\\\\") and path.drive.endswith(":"):
            share = _network_share(path.drive)
            if not share:
                return None
            path = Path(share).joinpath(*path.parts[1:])
        try:
            relative = path.relative_to(mount)
        except ValueError:
            return None
        if not relative.parts:
            return None
        for component in relative.parts:
            _check_component(component)
        if not all(Path(settings[key]).is_absolute() for key in ("config_file", "executable")):
            raise PackageCacheError("package_cache_rclone requires absolute executable and config_file paths")
        if not re.fullmatch(r"[\w -]+:[^:/\\]+(?:/[^:/\\]+)*/?", settings["remote"]):
            raise PackageCacheError("package_cache_rclone remote must name a remote and bucket prefix")
        return cls(settings["remote"].rstrip("/") + "/" + relative.as_posix(), settings)

    def _run(self, *args, input_bytes=None):
        # Match the managed mount's isolated reader profile. In particular, inherited
        # rclone filters or credentials must never silently alter a cached package.
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("AWS_", "RCLONE_"))}
        env.update(AWS_PROFILE=self.settings["aws_profile"], AWS_DEFAULT_REGION=self.settings["aws_region"],
                   AWS_SDK_LOAD_CONFIG="1", AWS_EC2_METADATA_DISABLED="true",
                   AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true",
                   AWS_CONFIG_FILE=os.path.expanduser("~/.aws/config"),
                   AWS_SHARED_CREDENTIALS_FILE=os.path.expanduser("~/.aws/credentials"))
        try:
            result = subprocess.run(
                [self.settings["executable"], "--config", self.settings["config_file"],
                 "--local-encoding", "Slash,Ctl,Del,Dot",
                 "--fast-list", "--s3-no-head-object", *args],
                input=input_bytes, capture_output=True, env=env, check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.CalledProcessError as exc:
            raise PackageCacheError("Cannot read %s: %s" %
                                    (self.remote, exc.stderr.decode("utf-8", "replace").strip())) from exc
        except OSError as exc:
            raise PackageCacheError("Cannot run rclone for %s: %s" % (self.remote, exc)) from exc
        return result.stdout

    def size(self):
        return json.loads(self._run("size", self.remote, "--json"))["bytes"]

    def _list(self):
        options = ["--no-modtime", "--no-mimetype"]
        entries = json.loads(self._run("lsjson", self.remote, "--recursive", *options))
        if not entries:
            # S3 accepts a list request for a nonexistent prefix. For an empty
            # variant the explicit directory marker must appear in its parent.
            parent, name = self.remote.rsplit("/", 1)
            siblings = json.loads(self._run("lsjson", parent, "--dirs-only", *options))
            if not any(entry["Name"] == name for entry in siblings):
                raise PackageCacheError("Missing S3 package directory: %s" % self.remote)
        return entries

    def copytree(self, destination):
        """Copy a validated S3 listing into Rez's exclusively owned cache directory."""
        directories = set()
        sizes = {}
        names = set()
        for entry in self._list():
            name = entry["Path"]
            for component in name.split("/"):
                _check_component(component)
            if name.casefold() in names:
                raise PackageCacheError("Conflicting Windows package paths at %r in %s" % (name, self.remote))
            names.add(name.casefold())
            if entry["IsDir"]:
                directories.add(name)
            else:
                sizes[name] = entry["Size"]
        for name in (*directories, *sizes):
            parent = name.rpartition("/")[0]
            if parent and parent not in directories:
                raise PackageCacheError("Missing or conflicting parent for %r in %s" % (name, self.remote))

        root = Path(destination)
        root.mkdir()
        for directory in sorted(directories):
            (root / directory).mkdir()
        if sizes:
            # Use only validated paths, even if the remote changes between listing
            # and transfer. The raw file list preserves spaces, Unicode and '#'.
            file_list = "\n".join(sizes).encode("utf-8") + b"\n"
            self._run("copy", self.remote, str(root.resolve()), "--transfers", "16", "--checkers", "16",
                      "--no-unicode-normalization", "--files-from-raw", "-", input_bytes=file_list)
            for name, size in sizes.items():
                if (root / name).stat().st_size != size:
                    raise PackageCacheError("Incomplete S3 package file: %s/%s" % (self.remote, name))
