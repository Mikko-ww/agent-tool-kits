"""Coordinate registry, packages, platform targets, installation, and state."""

from __future__ import annotations

import shutil
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import wraps
from pathlib import Path
from typing import Concatenate, ParamSpec, Protocol, TypeVar

from semver import Version

from atkits.home import AtkitsHome
from atkits.installers import InstallConflict, Installer
from atkits.models import AssetVersion, Catalog, InstallTarget, RegistryError
from atkits.packages import PackageError
from atkits.platforms import normalize_platform_ids, project_id, resolve_targets
from atkits.state import StateStore


class LifecycleError(RuntimeError):
    """Raised when a lifecycle operation cannot be completed."""


_P = ParamSpec("_P")
_T = TypeVar("_T")


def _serialize_mutation(
    method: Callable[Concatenate[Lifecycle, _P], _T],
) -> Callable[Concatenate[Lifecycle, _P], _T]:
    @wraps(method)
    def locked(self: Lifecycle, /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
        with self.state.lock:
            return method(self, *args, **kwargs)

    return locked


class RegistryProtocol(Protocol):
    def resolve(self, kind: str, name: str, version: str | None = None) -> AssetVersion: ...

    def refresh(self) -> Catalog: ...

    def cached(self) -> Catalog: ...


class PackageStoreProtocol(Protocol):
    def ensure(self, asset: AssetVersion) -> Path: ...

    def cached_asset(self, kind: str, name: str, version: str) -> AssetVersion | None: ...


@dataclass(frozen=True)
class AssetUpdateInfo:
    latest_version: str | None
    outdated: bool


@dataclass(frozen=True)
class OutdatedGroup:
    kind: str
    name: str
    scope: str
    project_id: str | None
    current_versions: tuple[str, ...]
    latest_version: str
    consumers: tuple[str, ...]
    project_root: Path | None = None


def resolve_record_project_root(
    record: object,
    explicit_root: Path | None = None,
) -> Path | None:
    if getattr(record, "scope", "global") != "project":
        return None
    expected_id = getattr(record, "project_id", None)
    if not isinstance(expected_id, str) or not expected_id:
        return None
    candidates: list[Path] = []
    if explicit_root is not None:
        candidates.append(explicit_root)
    stored_root = getattr(record, "project_root", None)
    if isinstance(stored_root, Path):
        candidates.append(stored_root)
    rec_path = getattr(record, "path", None)
    if isinstance(rec_path, Path):
        candidates.extend(rec_path.parents)
    for candidate in candidates:
        try:
            expanded = candidate.expanduser()
            if expanded.is_dir() and project_id(expanded) == expected_id:
                return expanded.resolve()
        except OSError:
            continue
    return None


def _is_version_outdated(installed_version: str | None, latest: AssetVersion) -> bool:
    if not installed_version:
        return False
    try:
        return Version.parse(installed_version) < latest.parsed_version
    except (ValueError, TypeError):
        return installed_version != latest.version


def _is_version_ahead(installed_version: str | None, latest: AssetVersion) -> bool:
    if not installed_version:
        return False
    try:
        return Version.parse(installed_version) > latest.parsed_version
    except (ValueError, TypeError):
        return False


def compare_record_version(record: object, catalog: Catalog | None) -> AssetUpdateInfo:
    version = getattr(record, "version", None)
    strategy = getattr(record, "strategy", None)
    kind = getattr(record, "kind", None)
    name = getattr(record, "name", None)
    if (
        catalog is None
        or strategy == "editable"
        or not isinstance(version, str)
        or not version
        or not isinstance(kind, str)
        or not isinstance(name, str)
    ):
        return AssetUpdateInfo(latest_version=None, outdated=False)
    try:
        latest = catalog.latest(kind, name)
    except RegistryError:
        return AssetUpdateInfo(latest_version=None, outdated=False)
    return AssetUpdateInfo(
        latest_version=latest.version,
        outdated=_is_version_outdated(version, latest),
    )


def collect_outdated_groups(
    records: list[InstallTarget] | tuple[InstallTarget, ...],
    catalog: Catalog | None,
    *,
    scope: str | None = None,
    kind: str | None = None,
) -> list[OutdatedGroup]:
    if catalog is None:
        return []
    grouped_versions: dict[tuple[str, str, str, str | None, str], list[str]] = {}
    grouped_consumers: dict[tuple[str, str, str, str | None, str], list[str]] = {}
    grouped_roots: dict[tuple[str, str, str, str | None, str], Path | None] = {}
    for record in records:
        record_scope = getattr(record, "scope", "global")
        record_kind = record.kind
        if scope is not None and record_scope != scope:
            continue
        if kind is not None and record_kind != kind:
            continue
        info = compare_record_version(record, catalog)
        if not info.outdated or info.latest_version is None or not record.version:
            continue
        group_key = (
            record_kind,
            record.name,
            record_scope,
            getattr(record, "project_id", None),
            info.latest_version,
        )
        versions = grouped_versions.setdefault(group_key, [])
        if record.version not in versions:
            versions.append(record.version)
        grouped_consumers.setdefault(group_key, []).extend(record.consumers)
        if grouped_roots.get(group_key) is None:
            grouped_roots[group_key] = resolve_record_project_root(record)

    result: list[OutdatedGroup] = []
    for key, versions in grouped_versions.items():
        rec_kind, rec_name, rec_scope, rec_project_id, latest_version = key
        result.append(
            OutdatedGroup(
                kind=rec_kind,
                name=rec_name,
                scope=rec_scope,
                project_id=rec_project_id,
                current_versions=tuple(versions),
                latest_version=latest_version,
                consumers=tuple(normalize_platform_ids(grouped_consumers[key])),
                project_root=grouped_roots[key],
            )
        )
    return result


@dataclass(frozen=True)
class InstallResult:
    targets: tuple[InstallTarget, ...]

    @property
    def version(self) -> str | None:
        return self.targets[0].version

    @property
    def path(self) -> Path:
        return self.targets[0].path

    @property
    def project_id(self) -> str | None:
        return self.targets[0].project_id


@dataclass(frozen=True)
class UpdatePlan:
    affected_consumers: set[str]
    path: Path | None
    current_version: str | None
    latest_version: str


@dataclass(frozen=True)
class StatusReport:
    record: InstallTarget
    healthy: bool


class Lifecycle:
    """Install, update, uninstall, and inspect versioned assets."""

    def __init__(
        self,
        home: AtkitsHome,
        registry: RegistryProtocol,
        package_store: PackageStoreProtocol,
        installer: Installer,
        state: StateStore,
        *,
        os_name: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.home = home
        self.registry = registry
        self.package_store = package_store
        self.installer = installer
        self.state = state
        self.os_name = os_name or _current_os_name()
        self.env = dict(env or {})

    @_serialize_mutation
    def install(
        self,
        kind: str,
        name: str,
        version: str | None = None,
        *,
        scope: str,
        platform_ids: list[str],
        method: str,
        project_root: Path | None = None,
    ) -> InstallResult:
        try:
            asset = self.registry.resolve(kind, name, version)
        except RegistryError:
            if version is None:
                raise
            asset = self.package_store.cached_asset(kind, name, version)
            if asset is None:
                raise
        if scope == "project":
            if project_root is None:
                raise LifecycleError("project scope requires project_root")
            resolved_project_root: Path | None = project_root.expanduser().resolve()
            cwd = resolved_project_root
            resolved_project_id = project_id(resolved_project_root)
        elif scope == "global":
            resolved_project_root = None
            cwd = Path.cwd()
            resolved_project_id = None
        else:
            raise LifecycleError(f"unsupported scope {scope!r}")

        targets = resolve_targets(scope, platform_ids, cwd, self.os_name, self.env)
        if not targets:
            raise LifecycleError(f"no physical targets for platforms {platform_ids!r}")

        package_dir = self.package_store.ensure(asset)
        records: list[InstallTarget] = []
        for target in targets:
            record = InstallTarget(
                kind=kind,
                name=name,
                scope=scope,
                project_id=resolved_project_id,
                version=asset.version,
                target_id=target.target_id,
                path=target.path / name,
                strategy=method,
                consumers=target.consumers,
                package_path=package_dir,
                artifact_sha256=asset.sha256,
                project_root=resolved_project_root,
            )
            existing = self.state.get_target(
                kind, name, scope, resolved_project_id, target.target_id
            )
            if existing is not None:
                existing_consumers = set(existing.consumers)
                requested_consumers = set(target.consumers)
                if existing.version != record.version:
                    if not existing_consumers.issubset(requested_consumers):
                        raise InstallConflict(
                            f"shared target version mismatch for {name}: "
                            f"{existing.version} -> {record.version}"
                        )
                    self.installer.uninstall(existing, existing.consumers)
                else:
                    merged_consumers = tuple(sorted(existing_consumers | requested_consumers))
                    record = replace(record, consumers=merged_consumers)
                    if existing.strategy != record.strategy:
                        if not existing_consumers.issubset(requested_consumers):
                            raise InstallConflict(
                                f"shared target strategy mismatch for {name}: "
                                f"{existing.strategy} -> {record.strategy}"
                            )
                        self.installer.uninstall(existing, existing.consumers)
                    elif self.installer.health(existing):
                        installed_record = replace(
                            existing,
                            consumers=merged_consumers,
                            project_root=resolved_project_root
                            if resolved_project_root is not None
                            else existing.project_root,
                        )
                        self.state.put(installed_record)
                        records.append(installed_record)
                        continue
                    elif record.strategy == "copy" and existing.content_sha256 is not None:
                        record = replace(record, content_sha256=existing.content_sha256)
            installed_record = self.installer.install(record, package_dir)
            self.state.put(installed_record)
            records.append(installed_record)
        return InstallResult(tuple(records))

    @_serialize_mutation
    def install_editable(
        self,
        source_path: Path,
        *,
        scope: str,
        platform_ids: list[str],
        project_root: Path | None = None,
        name: str | None = None,
        kind: str = "skill",
    ) -> InstallResult:
        if scope == "project":
            if project_root is None:
                raise LifecycleError("project scope requires project_root")
            resolved_project_root: Path | None = project_root.expanduser().resolve()
            cwd = resolved_project_root
            resolved_project_id = project_id(resolved_project_root)
        elif scope == "global":
            resolved_project_root = None
            cwd = Path.cwd()
            resolved_project_id = None
        else:
            raise LifecycleError(f"unsupported scope {scope!r}")

        resolved_source = source_path.expanduser().resolve()
        asset_name = name or resolved_source.name
        targets = resolve_targets(scope, platform_ids, cwd, self.os_name, self.env)
        if not targets:
            raise LifecycleError(f"no physical targets for platforms {platform_ids!r}")
        records: list[InstallTarget] = []
        for target in targets:
            record = InstallTarget(
                kind=kind,
                name=asset_name,
                scope=scope,
                project_id=resolved_project_id,
                version=None,
                target_id=target.target_id,
                path=target.path / asset_name,
                strategy="editable",
                consumers=target.consumers,
                source_path=resolved_source,
                project_root=resolved_project_root,
            )
            existing = self.state.get_target(
                kind, asset_name, scope, resolved_project_id, target.target_id
            )
            if existing is not None:
                existing_consumers = set(existing.consumers)
                requested_consumers = set(target.consumers)
                if existing.strategy == "editable" and existing.source_path == resolved_source:
                    merged_consumers = tuple(sorted(existing_consumers | requested_consumers))
                    record = replace(record, consumers=merged_consumers)
                    if self.installer.health(existing):
                        installed_record = replace(
                            existing,
                            consumers=merged_consumers,
                            project_root=resolved_project_root
                            if resolved_project_root is not None
                            else existing.project_root,
                        )
                        self.state.put(installed_record)
                        records.append(installed_record)
                        continue
                else:
                    if not existing_consumers.issubset(requested_consumers):
                        raise InstallConflict(
                            f"shared target conflict for {asset_name}: "
                            f"{existing.strategy} -> editable"
                        )
                    self.installer.uninstall(existing, existing.consumers)
            installed_record = self.installer.install(record, None)
            self.state.put(installed_record)
            records.append(installed_record)
        return InstallResult(tuple(records))

    @_serialize_mutation
    def update(
        self,
        kind: str,
        name: str,
        *,
        scope: str,
        project_root: Path | None = None,
    ) -> InstallResult:
        if scope == "global":
            resolved_project_root: Path | None = None
            records = self._records(kind, name, scope)
        elif scope == "project":
            if project_root is not None:
                resolved_project_root = project_root.expanduser().resolve()
                records = self._records(kind, name, scope, project_id(resolved_project_root))
            else:
                records = self._records(kind, name, scope)
                if not records:
                    raise LifecycleError(f"no installed targets for {kind} {name!r} in {scope}")
                project_ids = {record.project_id for record in records}
                if len(project_ids) > 1:
                    raise LifecycleError(
                        f"存在多个项目的 {kind} {name!r} 安装记录，请通过 --project-root 指定项目目录"
                    )
                resolved_project_root = resolve_record_project_root(records[0])
                if resolved_project_root is None:
                    raise LifecycleError(
                        f"无法核实 {kind} {name!r} 的项目根目录，请通过 --project-root 指定"
                    )
        else:
            raise LifecycleError(f"unsupported scope {scope!r}")

        if not records:
            raise LifecycleError(f"no installed targets for {kind} {name!r} in {scope}")
        managed = [record for record in records if record.strategy in {"symlink", "copy"}]
        if not managed:
            raise LifecycleError(f"{kind} {name!r} 为 editable 安装，不参与远端版本更新")
        latest = self.registry.resolve(kind, name)
        ahead = [
            record.version
            for record in managed
            if _is_version_ahead(record.version, latest) and record.version is not None
        ]
        if ahead:
            raise LifecycleError(
                f"{kind} {name!r} 当前版本 {ahead[0]} 高于最新稳定版 {latest.version}；"
                f"如需回退请使用 atkits install {name}@{latest.version}"
            )
        if all(
            record.version == latest.version and self.installer.health(record) for record in managed
        ):
            return InstallResult(tuple(managed))

        by_method: dict[str, set[str]] = {}
        for record in managed:
            by_method.setdefault(record.strategy, set()).update(record.consumers)
        updated_targets: list[InstallTarget] = []
        for method, consumers in by_method.items():
            result = self.install(
                kind,
                name,
                latest.version,
                scope=scope,
                platform_ids=sorted(consumers),
                method=method,
                project_root=resolved_project_root,
            )
            updated_targets.extend(result.targets)
        return InstallResult(tuple(updated_targets))

    def installed_kinds(self, name: str, *, scope: str) -> list[str]:
        return sorted(
            {
                record.kind
                for record in self.state.all()
                if record.name == name and record.scope == scope
            }
        )

    def plan_update(self, kind: str, name: str, *, scope: str) -> UpdatePlan:
        records = self._records(kind, name, scope)
        latest = self.registry.resolve(kind, name)
        affected = {
            consumer
            for record in records
            if record.strategy != "editable" and _is_version_outdated(record.version, latest)
            for consumer in record.consumers
        }
        path = records[0].path if records else None
        current_version = records[0].version if records else None
        return UpdatePlan(
            affected_consumers=affected,
            path=path,
            current_version=current_version,
            latest_version=latest.version,
        )

    @_serialize_mutation
    def uninstall(
        self,
        kind: str,
        name: str,
        *,
        scope: str,
        platform_ids: list[str],
        project_root: Path | None = None,
    ) -> list[InstallTarget]:
        if scope == "project":
            if project_root is None:
                raise LifecycleError("project scope requires project_root")
            resolved_project_id = project_id(project_root)
        else:
            resolved_project_id = None
        records = self._records(kind, name, scope, resolved_project_id)
        updated_records: list[InstallTarget] = []
        requested = set(normalize_platform_ids(platform_ids))
        for record in records:
            consumers = requested & set(record.consumers)
            if not consumers:
                updated_records.append(record)
                continue
            updated = self.installer.uninstall(record, consumers)
            if updated.consumers:
                self.state.put(updated)
            else:
                self.state.remove(
                    kind,
                    name,
                    scope,
                    resolved_project_id,
                    record.target_id,
                )
            updated_records.append(updated)
        return updated_records

    def status(self) -> list[StatusReport]:
        return [
            StatusReport(record=record, healthy=self.installer.health(record))
            for record in self.state.all()
        ]

    def check(self) -> Catalog:
        return self.registry.refresh()

    def cached_catalog(self) -> Catalog | None:
        cached = getattr(self.registry, "cached", None)
        if not callable(cached):
            return None
        try:
            return cached()
        except RegistryError:
            return None

    @_serialize_mutation
    def doctor(self, fix: bool = False) -> list[StatusReport]:
        reports = self.status()
        if fix:
            for report in reports:
                if report.healthy:
                    continue
                try:
                    self._repair_target(report.record)
                except (LifecycleError, InstallConflict, RegistryError, PackageError, OSError):
                    continue
            reports = self.status()
        return reports

    def _repair_target(self, record: InstallTarget) -> None:
        target = record.path
        if record.strategy == "editable":
            source = record.source_path
            if source is None or not source.is_dir():
                return
            if target.is_symlink() and not target.exists():
                target.unlink()
            if (not target.exists() and not target.is_symlink()) or (
                target.is_symlink() and target.resolve() == source.resolve()
            ):
                self.installer.install(record, None)
            return

        if record.strategy == "symlink":
            package_dir = self._ensure_repair_package(record)
            if package_dir is None:
                return
            updated_record = replace(record, package_path=package_dir)
            if target.is_symlink() and not target.exists():
                target.unlink()
            if (not target.exists() and not target.is_symlink()) or (
                target.is_symlink() and target.resolve() == package_dir.resolve()
            ):
                installed = self.installer.install(updated_record, package_dir)
                if installed != record:
                    self.state.put(installed)
            return

        if record.strategy == "copy":
            if target.exists() or target.is_symlink():
                return
            package_dir = self._ensure_repair_package(record)
            if package_dir is None:
                return
            installed = self.installer.install(
                replace(record, package_path=package_dir), package_dir
            )
            self.state.put(installed)

    def _ensure_repair_package(self, record: InstallTarget) -> Path | None:
        pkg = record.package_path
        if pkg is not None and pkg.is_dir():
            if any(entry.name != ".atkits-package.json" for entry in pkg.iterdir()):
                return pkg
            try:
                if pkg.resolve().is_relative_to(self.home.packages_path.resolve()):
                    marker = pkg / ".atkits-package.json"
                    if marker.is_file():
                        marker.unlink()
                    pkg.rmdir()
            except OSError:
                return None

        if record.version is None:
            return None
        try:
            asset = self.registry.resolve(record.kind, record.name, record.version)
        except RegistryError:
            asset = self.package_store.cached_asset(record.kind, record.name, record.version)
        if asset is None:
            return None
        return self.package_store.ensure(asset)

    @_serialize_mutation
    def prune_cache(self) -> list[Path]:
        referenced = {
            record.package_path.resolve()
            for record in self.state.all()
            if record.package_path is not None
        }
        removed: list[Path] = []
        for kind_dir in self.home.packages_path.iterdir():
            if not kind_dir.is_dir():
                continue
            for name_dir in kind_dir.iterdir():
                if not name_dir.is_dir():
                    continue
                for version_dir in name_dir.iterdir():
                    if version_dir.is_dir() and version_dir.resolve() not in referenced:
                        shutil.rmtree(version_dir)
                        removed.append(version_dir)
        return removed

    def _records(
        self,
        kind: str,
        name: str,
        scope: str,
        project_id_value: str | None = None,
    ) -> list[InstallTarget]:
        return [
            record
            for record in self.state.all()
            if record.kind == kind
            and record.name == name
            and record.scope == scope
            and (project_id_value is None or record.project_id == project_id_value)
        ]


def _current_os_name() -> str:
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform == "win32":
        return "windows"
    return "linux"
