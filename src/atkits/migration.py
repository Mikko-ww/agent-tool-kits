"""Plan and execute the explicit migration of legacy vault skill names."""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from atkits.github import GitHubError
from atkits.home import AtkitsHome
from atkits.installers import InstallConflict, Installer
from atkits.models import AssetVersion, Catalog, InstallTarget, RegistryError
from atkits.packages import PackageStore, sha256_tree
from atkits.platforms import PlatformError, project_id, resolve_targets
from atkits.registry import read_cached_catalog
from atkits.state import StateStore

RENAMES = {
    "ai-image-prompt-engineer": "mk-ai-image-prompt-engineer",
    "character-design": "mk-character-design",
    "decision-first-reporting": "mk-decision-first-reporting",
    "gh-research": "mk-gh-research",
    "project-learned-skills": "mk-project-learned-skills",
    "searching-github-projects": "mk-searching-github-projects",
    "skill-lookup": "mk-skill-lookup",
    "skill-smith": "mk-skill-smith",
}
_MIGRATION_ERRORS = (OSError, RuntimeError, ValueError, GitHubError)


@dataclass(frozen=True)
class MigrationItem:
    old: InstallTarget
    new_path: Path
    project_root: Path | None
    asset: AssetVersion | None = None
    existing: InstallTarget | None = None
    blocked: str | None = None


@dataclass(frozen=True)
class MigrationResult:
    item: MigrationItem
    status: str
    detail: str = ""


MigrationGroup = tuple[MigrationItem, ...]
MigrationKey = tuple[str, str, str | None]


def _slot(path: Path) -> str:
    # Resolve the parent only; the leaf is an install slot, not the package it links to.
    return os.path.normcase(str(path.parent.resolve() / path.name))


def _is_link(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _present(path: Path) -> bool:
    return path.exists() or _is_link(path)


class SkillNameMigration:
    def __init__(
        self,
        home: AtkitsHome,
        *,
        os_name: str,
        env: Mapping[str, str],
        project_roots: Sequence[Path] = (),
    ) -> None:
        self.home = home
        self.os_name = os_name
        self.env = env
        self.project_roots = project_roots
        self.installer = Installer(home)

    def plan(self) -> dict[MigrationKey, MigrationGroup]:
        records = StateStore.snapshot(self.home)
        old_records = [r for r in records if r.kind == "skill" and r.name in RENAMES]
        if not old_records:
            return {}
        catalog = read_cached_catalog(self.home) if self.home.catalog_path.is_file() else None
        by_key = {record.key(): record for record in records}
        by_slot: dict[str, list[InstallTarget]] = defaultdict(list)
        for record in records:
            try:
                by_slot[_slot(record.path)].append(record)
            except (OSError, RuntimeError):
                # Target path resolution errors are reported on the corresponding rows.
                continue

        groups: dict[MigrationKey, list[MigrationItem]] = defaultdict(list)
        for old in old_records:
            item = MigrationItem(old, old.path.parent / RENAMES[old.name], None)
            try:
                item = self._inspect(item, catalog, by_key, by_slot)
            except (OSError, RuntimeError, ValueError) as exc:
                item = replace(item, blocked=str(exc))
            groups[(old.name, old.scope, old.project_id)].append(item)
        plan = {}
        for key, items in groups.items():
            any_blocked = any(item.blocked for item in items)
            plan[key] = tuple(
                replace(item, blocked="同组有阻塞项，整组保留旧名")
                if any_blocked and item.blocked is None
                else item
                for item in items
            )
        return plan

    def _inspect(
        self,
        item: MigrationItem,
        catalog: Catalog | None,
        by_key: Mapping[str, InstallTarget],
        by_slot: Mapping[str, list[InstallTarget]],
    ) -> MigrationItem:
        old = item.old
        if old.strategy not in {"copy", "symlink"} or not old.version:
            return replace(item, blocked="不是受管发布版（例如 editable）")
        if not old.path.is_absolute() or old.path.name != old.name:
            return replace(item, blocked="旧安装路径与资产名不一致")

        root = None
        if old.scope == "project" and old.project_id:
            candidates = (*self.project_roots, *old.path.parents)
            root = next(
                (
                    candidate.expanduser().resolve()
                    for candidate in candidates
                    if candidate.expanduser().is_dir() and project_id(candidate) == old.project_id
                ),
                None,
            )
            if root is None:
                return replace(item, blocked="无法核实项目根目录，请指定 --project-root")
        elif old.scope != "global" or old.project_id is not None:
            return replace(item, blocked="无法核实安装范围")
        item = replace(item, project_root=root)

        try:
            targets = resolve_targets(
                old.scope, list(old.consumers), root or Path.cwd(), self.os_name, self.env
            )
        except PlatformError as exc:
            return replace(item, blocked=f"无法核实平台路径：{exc}")
        parent = old.path.parent.resolve()
        if not any(
            target.path.resolve() == parent and set(target.consumers) == set(old.consumers)
            for target in targets
        ):
            return replace(item, blocked="旧物理路径或共享平台与当前配置不一致")

        item = replace(item, new_path=parent / item.new_path.name)
        if by_slot.get(_slot(old.path)) != [old]:
            return replace(item, blocked="旧路径被其他安装记录占用或共享关系不明确")
        if catalog is None:
            return replace(item, blocked="没有 catalog 缓存，请先运行 atkits check")
        try:
            asset = catalog.require_version("skill", item.new_path.name, old.version)
        except RegistryError:
            return replace(item, blocked="catalog 未提供同版本的新名包")
        item = replace(item, asset=asset)

        expected = replace(old, name=asset.name, path=item.new_path)
        existing = by_key.get(expected.key())
        owners = by_slot.get(_slot(item.new_path), [])
        if existing is None:
            if owners or _present(item.new_path):
                return replace(item, blocked="新名路径已占用，不覆盖")
        elif (
            owners != [existing]
            or existing.version != asset.version
            or existing.artifact_sha256 != asset.sha256
            or existing.strategy != old.strategy
            or set(existing.consumers) != set(old.consumers)
            or not self._healthy(existing)
        ):
            return replace(item, blocked="已有新名安装与计划不一致，不覆盖")

        if _present(old.path):
            if not self._healthy(old):
                return replace(item, blocked="旧安装不健康或已被修改，不处理")
        elif existing is None:
            return replace(item, blocked="旧路径缺失，且没有可核实的新名安装")
        return replace(item, existing=existing)

    def _healthy(self, record: InstallTarget) -> bool:
        target = record.path
        if record.strategy == "copy" and _is_link(target):
            return False
        return (
            target.is_dir()
            and (target / "SKILL.md").is_file()
            and not _is_link(target / "SKILL.md")
            and self.installer.health(record)
        )

    def apply(
        self,
        confirmed: dict[MigrationKey, MigrationGroup],
        store: PackageStore,
        *,
        keep_old: bool = False,
    ) -> list[MigrationResult]:
        state = StateStore(self.home)
        results = []
        with state.lock:
            for key, group in confirmed.items():
                if any(item.blocked for item in group):
                    continue
                try:
                    if self.plan().get(key) != group:
                        raise InstallConflict("预览后状态、目标路径或 catalog 已变化，请重新预览")
                    self._apply_group(group, state, store, keep_old, results)
                except _MIGRATION_ERRORS as exc:
                    remaining = [item for item in group if not any(r.item == item for r in results)]
                    results.extend(
                        MigrationResult(item, "incomplete", str(exc)) for item in remaining
                    )
        return results

    def _apply_group(
        self,
        group: MigrationGroup,
        state: StateStore,
        store: PackageStore,
        keep_old: bool,
        results: list[MigrationResult],
    ) -> None:
        verified: dict[AssetVersion, tuple[Path, str]] = {}
        installed = []
        for item in group:
            asset = item.asset
            if asset is None:
                raise InstallConflict("预览没有确定的新名包")
            if asset not in verified:
                package = store.ensure(asset, reverify_cached=True)
                verified[asset] = (package, sha256_tree(package))
            package, digest = verified[asset]
            if item.existing is None:
                record = replace(
                    item.old,
                    name=asset.name,
                    path=item.new_path,
                    package_path=package,
                    source_path=None,
                    artifact_sha256=asset.sha256,
                    content_sha256=None,
                )
                record = self.installer.install(record, package, replace_existing=False)
                if not self._healthy(record) or sha256_tree(item.new_path) != digest:
                    raise InstallConflict(f"新名安装未通过验证：{item.new_path}")
                state.put(record)
            else:
                record = item.existing
            installed.append((item, record, package, digest))

        for item, record, package, digest in installed:
            saved = state.get_target(
                record.kind, record.name, record.scope, record.project_id, record.target_id
            )
            if (
                saved != record
                or record.package_path != package
                or not self._healthy(record)
                or sha256_tree(item.new_path) != digest
            ):
                raise InstallConflict(f"新名安装未通过验证：{item.new_path}")
        if keep_old:
            results.extend(MigrationResult(item, "kept") for item in group)
            return

        # No uninstall until all new targets in the group pass verification.
        current_catalog = read_cached_catalog(self.home)
        for asset in verified:
            if current_catalog.require_version("skill", asset.name, asset.version) != asset:
                raise InstallConflict("迁移期间 catalog 已变化，请重新预览")
        for item in group:
            old = item.old
            if (
                state.get_target(old.kind, old.name, old.scope, old.project_id, old.target_id)
                != old
            ):
                raise InstallConflict(f"旧安装记录已变化：{old.path}")
            if _slot(item.old.path) != _slot(item.new_path.with_name(item.old.name)):
                raise InstallConflict(f"旧路径在迁移过程中发生变化：{item.old.path}")
            if _present(item.old.path) and not self._healthy(item.old):
                raise InstallConflict(f"旧安装在迁移过程中发生变化：{item.old.path}")
        for item in group:
            old = item.old
            physical_old = replace(old, path=item.new_path.with_name(old.name))
            updated = self.installer.uninstall(physical_old, old.consumers)
            if updated.consumers:
                state.put(updated)
                raise InstallConflict(f"还有平台引用旧路径：{old.path}")
            state.remove(old.kind, old.name, old.scope, old.project_id, old.target_id)
            results.append(MigrationResult(item, "migrated"))
