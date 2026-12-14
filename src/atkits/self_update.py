"""Self-update atkits from a private GitHub Release wheel."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from packaging.version import InvalidVersion, Version

from atkits import __version__
from atkits.models import AssetVersion, Catalog
from atkits.packages import sha256_file


class SelfUpdateError(RuntimeError):
    """Raised when atkits cannot safely update itself."""


@dataclass(frozen=True)
class CliUpdateInfo:
    current_version: str
    latest_version: str
    outdated: bool


def latest_cli_wheel(registry: Catalog) -> AssetVersion:
    try:
        return registry.latest("cli", "atkits")
    except Exception as exc:
        raise SelfUpdateError("catalog does not contain a CLI wheel") from exc


def inspect_cli_update(
    registry: Catalog | None,
    *,
    current_version: str = __version__,
) -> CliUpdateInfo | None:
    if registry is None:
        return None
    try:
        latest = latest_cli_wheel(registry)
        outdated = Version(current_version) < Version(latest.version)
    except (SelfUpdateError, InvalidVersion):
        return None
    return CliUpdateInfo(
        current_version=current_version,
        latest_version=latest.version,
        outdated=outdated,
    )


def self_update(
    uv_executable: str | Callable[[list[str]], None] = "uv",
    *,
    registry: Catalog | None = None,
    downloader: Callable[[AssetVersion, Path], None] | None = None,
) -> Version:
    if registry is None:
        raise SelfUpdateError("self-update requires a catalog")
    if downloader is None:
        raise SelfUpdateError("self-update requires a downloader")

    asset = latest_cli_wheel(registry)
    with tempfile.TemporaryDirectory(prefix="atkits-self-update-") as temporary:
        destination = Path(temporary) / asset.archive
        downloader(asset, destination)
        actual_hash = sha256_file(destination)
        if actual_hash != asset.sha256:
            raise SelfUpdateError(
                f"CLI wheel sha256 mismatch: expected {asset.sha256}, got {actual_hash}"
            )
        command = ["tool", "install", "--force", str(destination)]
        if callable(uv_executable):
            uv_executable(command)
        else:
            if shutil.which(uv_executable) is None:
                raise SelfUpdateError("uv executable not found")
            completed = subprocess.run(
                [uv_executable, *command],
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if completed.returncode != 0:
                detail = (completed.stderr or "").strip() or (completed.stdout or "").strip()
                raise SelfUpdateError(
                    f"uv tool install failed (退出码 {completed.returncode}): "
                    f"{detail or 'uv 未返回可解码的输出'}"
                )
    return Version(asset.version)
