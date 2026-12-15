"""Filesystem installation strategies for physical targets."""

from __future__ import annotations

import dataclasses
import os
import shutil
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from atkits.home import AtkitsHome
from atkits.models import InstallTarget
from atkits.packages import PackageError, sha256_tree


class InstallConflict(RuntimeError):
    """Raised when a target cannot be safely replaced or removed."""


class BackupStore:
    """Move replaced real directories into a timestamped backup area."""

    def __init__(self, home: AtkitsHome) -> None:
        self.root = home.backup_path

    def backup(self, path: Path) -> Path:
        if path.is_symlink():
            raise InstallConflict(f"refusing to back up symlink: {path}")
        if not path.exists():
            raise InstallConflict(f"cannot back up missing path: {path}")
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        destination_dir = self.root / f"backup-{stamp}-{uuid.uuid4().hex[:8]}"
        destination_dir.mkdir(parents=True, exist_ok=False)
        destination = destination_dir / path.name
        shutil.move(str(path), str(destination))
        return destination


class Installer:
    """Install and uninstall symlink, copy, and editable targets safely."""

    def __init__(self, home: AtkitsHome, backup_store: BackupStore | None = None) -> None:
        self.home = home
        self.backup_store = backup_store or BackupStore(home)

    def install(
        self, record: InstallTarget, package_dir: Path | None, *, replace_existing: bool = True
    ) -> InstallTarget:
        if record.strategy == "editable":
            source = record.source_path
            if source is None:
                raise InstallConflict("editable target requires source_path")
            self._install_symlink(record, source, replace_existing)
            return record
        if record.strategy == "symlink":
            if package_dir is None:
                raise InstallConflict("symlink target requires package_dir")
            self._install_symlink(record, package_dir, replace_existing)
            return record
        if record.strategy == "copy":
            if package_dir is None:
                raise InstallConflict("copy target requires package_dir")
            return self._install_copy(record, package_dir, replace_existing)
        raise InstallConflict(f"unsupported strategy {record.strategy!r}")

    def uninstall(self, record: InstallTarget, consumers: Iterable[str]) -> InstallTarget:
        remaining = set(record.consumers) - set(consumers)
        updated = dataclasses.replace(record, consumers=tuple(sorted(remaining)))
        if remaining:
            return updated

        target = record.target_path
        if not target.exists() and not target.is_symlink():
            return updated

        if record.strategy in {"symlink", "editable"}:
            expected = record.source_path if record.strategy == "editable" else record.package_path
            if expected is None:
                raise InstallConflict("managed symlink target has no expected source")
            if not target.is_symlink() or target.resolve() != expected.resolve():
                raise InstallConflict(f"target is not managed by atkits: {target}")
            target.unlink()
            return updated

        if record.strategy == "copy":
            if not target.is_dir():
                raise InstallConflict(f"copy target is not a directory: {target}")
            if sha256_tree(target) != record.content_sha256:
                raise InstallConflict(f"local modification detected: {target}")
            self.backup_store.backup(target)
            return updated

        raise InstallConflict(f"unsupported strategy {record.strategy!r}")

    def health(self, record: InstallTarget) -> bool:
        target = record.target_path
        if record.strategy in {"symlink", "editable"}:
            expected = record.source_path if record.strategy == "editable" else record.package_path
            if expected is None or not target.is_symlink():
                return False
            try:
                if not expected.is_dir() or not target.is_dir():
                    return False
                if target.resolve() != expected.resolve():
                    return False
                return any(expected.iterdir())
            except OSError:
                return False
        if record.strategy == "copy":
            if target.is_symlink() or not target.is_dir():
                return False
            try:
                return sha256_tree(target) == record.content_sha256
            except PackageError:
                return False
        return False

    def _install_symlink(self, record: InstallTarget, source: Path, replace_existing: bool) -> None:
        target = record.target_path
        expected = source.resolve()
        if replace_existing and (target.exists() or target.is_symlink()):
            if target.is_symlink() and target.resolve() == expected:
                target.unlink()
            else:
                raise InstallConflict(f"target is not managed by atkits: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(str(expected), str(target), target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            if record.strategy == "editable":
                hint = "请先取得符号链接权限后重试，或改用发布版并指定 --method copy。"
            else:
                hint = "请加上 --method copy 后重试。"
            raise InstallConflict(
                f"Windows 创建符号链接权限不足（WinError 1314）。\n{hint}\n目标路径：{target}"
            ) from exc

    def _install_copy(
        self, record: InstallTarget, package_dir: Path, replace_existing: bool
    ) -> InstallTarget:
        target = record.target_path
        if replace_existing and (target.exists() or target.is_symlink()):
            if target.is_symlink() or not target.is_dir():
                raise InstallConflict(f"target is not a managed copy: {target}")
            if sha256_tree(target) != record.content_sha256:
                raise InstallConflict(f"local modification detected: {target}")
            self.backup_store.backup(target)

        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(package_dir, target)
        content_sha256 = sha256_tree(target)
        return dataclasses.replace(record, content_sha256=content_sha256)
