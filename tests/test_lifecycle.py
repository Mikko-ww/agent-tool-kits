from dataclasses import replace
from pathlib import Path

import pytest

from atkits.lifecycle import (
    AssetUpdateInfo,
    InstallConflict,
    LifecycleError,
    collect_outdated_groups,
    compare_record_version,
)
from tests.conftest import _make_asset, _make_skill_package


def test_install_update_and_offline_rollback(lifecycle):
    installed = lifecycle.install(
        "skill", "foo", "1.0.0", platform_ids=["codex"], scope="global", method="symlink"
    )
    assert installed.version == "1.0.0"
    updated = lifecycle.update("skill", "foo", scope="global")
    assert updated.version == "1.1.0"
    lifecycle.fake_registry.set_offline(True)
    rolled_back = lifecycle.install(
        "skill", "foo", "1.0.0", platform_ids=["codex"], scope="global", method="symlink"
    )
    assert rolled_back.version == "1.0.0"


def test_shared_target_rejects_version_mismatch(lifecycle, project_root):
    lifecycle.install(
        "skill",
        "foo",
        "1.0.0",
        platform_ids=["codex"],
        scope="project",
        project_root=project_root,
        method="symlink",
    )
    with pytest.raises(InstallConflict, match="shared target"):
        lifecycle.install(
            "skill",
            "foo",
            "1.1.0",
            platform_ids=["cursor"],
            scope="project",
            project_root=project_root,
            method="symlink",
        )


def test_project_targets_are_isolated_by_project_id(lifecycle, project_root, other_project_root):
    first = lifecycle.install(
        "skill",
        "foo",
        "1.0.0",
        platform_ids=["codex"],
        scope="project",
        project_root=project_root,
        method="symlink",
    )
    second = lifecycle.install(
        "skill",
        "foo",
        "1.1.0",
        platform_ids=["codex"],
        scope="project",
        project_root=other_project_root,
        method="symlink",
    )
    assert first.path != second.path
    assert first.project_id != second.project_id
    assert first.version == "1.0.0"
    assert second.version == "1.1.0"


def test_update_shared_target_reports_all_affected_consumers(lifecycle):
    lifecycle.install(
        "skill",
        "foo",
        "1.0.0",
        platform_ids=["codex", "cursor"],
        scope="global",
        method="symlink",
    )
    plan = lifecycle.plan_update("skill", "foo", scope="global")
    assert set(plan.affected_consumers) == {"codex", "cursor"}
    assert plan.path.name == "foo"


def test_uninstall_removed_remote_asset_still_uses_local_state(lifecycle):
    lifecycle.install("plugin", "bar", platform_ids=["cursor"], scope="global", method="copy")
    lifecycle.fake_registry.remove("plugin", "bar")
    lifecycle.uninstall("plugin", "bar", scope="global", platform_ids=["cursor"])
    assert lifecycle.state.all() == []


def test_status_reports_unhealthy_target(lifecycle):
    installed = lifecycle.install(
        "skill", "foo", platform_ids=["codex"], scope="global", method="symlink"
    )
    reports = lifecycle.status()
    assert reports[0].record == installed.targets[0]
    assert reports[0].healthy is True
    installed.targets[0].path.unlink()
    reports = lifecycle.status()
    assert reports[0].healthy is False


def test_prune_cache_removes_unreferenced_package(lifecycle, home):
    unreferenced = home.packages_path / "skills" / "foo" / "0.9.0"
    unreferenced.mkdir(parents=True)
    (unreferenced / "SKILL.md").write_text("old", encoding="utf-8")

    removed = lifecycle.prune_cache()

    assert unreferenced in removed
    assert not unreferenced.exists()


def test_uninstall_project_requires_project_root(lifecycle):
    with pytest.raises(LifecycleError):
        lifecycle.uninstall("skill", "foo", scope="project", platform_ids=["codex"])


def test_install_editable_uses_source_path(lifecycle, source_repo):
    result = lifecycle.install_editable(
        source_repo.skill_path,
        scope="global",
        platform_ids=["codex"],
    )
    assert result.path == platform_env_global_path(lifecycle, "foo")
    assert result.targets[0].strategy == "editable"
    assert result.targets[0].source_path == source_repo.skill_path
    assert result.targets[0].package_path is None


def platform_env_global_path(lifecycle, name: str) -> Path:
    return Path(lifecycle.env["HOME"]) / ".agents/skills" / name


def test_compare_record_version_covers_outdated_latest_prerelease_editable_and_missing(
    catalog, install_target
):
    outdated = replace(install_target, version="1.0.0")
    assert compare_record_version(outdated, catalog) == AssetUpdateInfo("1.1.0", True)
    assert compare_record_version(install_target, catalog) == AssetUpdateInfo("1.1.0", False)

    prerelease = replace(install_target, version="1.2.0-beta.1")
    assert compare_record_version(prerelease, catalog) == AssetUpdateInfo("1.1.0", False)

    editable = replace(install_target, version=None, strategy="editable")
    assert compare_record_version(editable, catalog) == AssetUpdateInfo(None, False)

    missing = replace(install_target, name="legacy-unlisted")
    assert compare_record_version(missing, catalog) == AssetUpdateInfo(None, False)
    assert compare_record_version(outdated, None) == AssetUpdateInfo(None, False)


def test_collect_outdated_groups_separates_scopes_and_merges_consumers(
    catalog, install_target, project_install_target
):
    records = [
        replace(install_target, version="1.0.0", consumers=("codex",)),
        replace(install_target, version="1.0.0", target_id="cursor", consumers=("cursor",)),
        install_target,
        replace(project_install_target, version="1.0.0", consumers=("codex",)),
    ]
    groups = collect_outdated_groups(records, catalog)
    assert [
        (g.kind, g.name, g.scope, g.current_versions, g.latest_version, g.consumers) for g in groups
    ] == [
        ("skill", "foo", "global", ("1.0.0",), "1.1.0", ("codex", "cursor")),
        ("skill", "foo", "project", ("1.0.0",), "1.1.0", ("codex",)),
    ]


def test_update_skips_reinstall_when_already_latest_and_healthy(lifecycle):
    lifecycle.install(
        "plugin", "bar", "1.1.0", platform_ids=["cursor"], scope="global", method="copy"
    )
    downloads_before = lifecycle.package_store.package_downloads
    backups_before = list(lifecycle.home.backup_path.iterdir())

    updated = lifecycle.update("plugin", "bar", scope="global")
    assert updated.version == "1.1.0"
    assert lifecycle.package_store.package_downloads == downloads_before
    assert list(lifecycle.home.backup_path.iterdir()) == backups_before


def test_update_rejects_editable_and_ahead_prerelease(lifecycle, source_repo, tmp_path):
    lifecycle.install_editable(
        source_repo.skill_path,
        scope="global",
        platform_ids=["codex"],
    )
    with pytest.raises(LifecycleError, match="editable"):
        lifecycle.update("skill", "foo", scope="global")

    lifecycle.uninstall("skill", "foo", scope="global", platform_ids=["codex"])
    beta_pkg = _make_skill_package(tmp_path / "beta", "foo", "1.2.0-beta.1")
    beta_asset = _make_asset("skill", "foo", "1.2.0-beta.1", 99)
    lifecycle.fake_registry.assets[("skill", "foo")]["1.2.0-beta.1"] = beta_asset
    lifecycle.package_store.packages[("skill", "foo", "1.2.0-beta.1")] = beta_pkg
    lifecycle.package_store.assets[("skill", "foo", "1.2.0-beta.1")] = beta_asset

    lifecycle.install(
        "skill", "foo", "1.2.0-beta.1", platform_ids=["codex"], scope="global", method="symlink"
    )
    with pytest.raises(LifecycleError, match="高于最新稳定版"):
        lifecycle.update("skill", "foo", scope="global")


def test_shared_target_same_version_install_merges_consumers_and_preserves_on_uninstall(lifecycle):
    lifecycle.install(
        "skill", "foo", "1.1.0", platform_ids=["codex"], scope="global", method="symlink"
    )
    merged = lifecycle.install(
        "skill", "foo", "1.1.0", platform_ids=["cursor"], scope="global", method="symlink"
    )
    agents_record = next(t for t in merged.targets if t.target_id == "agents")
    assert agents_record.consumers == ("codex", "cursor")

    lifecycle.uninstall("skill", "foo", scope="global", platform_ids=["cursor"])
    remaining = lifecycle.state.get_target("skill", "foo", "global", None, "agents")
    assert remaining is not None
    assert remaining.consumers == ("codex",)
    assert remaining.path.is_symlink()


def test_shared_target_same_version_strategy_switch_protects_other_consumers_and_local_edits(
    lifecycle,
):
    lifecycle.install(
        "skill", "foo", "1.1.0", platform_ids=["codex"], scope="global", method="copy"
    )
    with pytest.raises(InstallConflict, match="strategy mismatch"):
        lifecycle.install(
            "skill", "foo", "1.1.0", platform_ids=["cursor"], scope="global", method="symlink"
        )

    switched = lifecycle.install(
        "skill", "foo", "1.1.0", platform_ids=["codex"], scope="global", method="symlink"
    )
    assert switched.targets[0].strategy == "symlink"
    assert switched.targets[0].path.is_symlink()

    lifecycle.install(
        "skill", "foo", "1.1.0", platform_ids=["codex"], scope="global", method="copy"
    )
    (switched.path / "user-edit.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(InstallConflict, match="local modification"):
        lifecycle.install(
            "skill", "foo", "1.1.0", platform_ids=["codex"], scope="global", method="symlink"
        )


def test_editable_shared_target_merges_consumers(lifecycle, source_repo):
    lifecycle.install_editable(
        source_repo.skill_path,
        scope="global",
        platform_ids=["codex"],
    )
    merged = lifecycle.install_editable(
        source_repo.skill_path,
        scope="global",
        platform_ids=["cursor"],
    )
    agents_record = next(t for t in merged.targets if t.target_id == "agents")
    assert agents_record.consumers == ("codex", "cursor")


def test_doctor_fix_restores_missing_package_and_dangling_symlink_without_overwriting_edits(
    lifecycle, tmp_path
):
    import shutil

    installed = lifecycle.install(
        "skill", "foo", "1.1.0", platform_ids=["codex"], scope="global", method="symlink"
    )
    target = installed.targets[0].path
    pkg = installed.targets[0].package_path
    assert pkg is not None
    shutil.rmtree(pkg)
    assert lifecycle.doctor(fix=False)[0].healthy is False

    # FakePackageStore returns cached path without extracting; simulate real extraction on ensure.
    original_ensure = lifecycle.package_store.ensure

    def restoring_ensure(asset):
        path = original_ensure(asset)
        if not path.exists():
            created = _make_skill_package(path.parent, asset.name, asset.version)
            if created != path:
                created.rename(path)
        return path

    lifecycle.package_store.ensure = restoring_ensure
    repaired = lifecycle.doctor(fix=True)
    assert repaired[0].healthy is True
    assert target.is_symlink() and (target / "SKILL.md").is_file()

    # Dangling symlink pointing to an unrelated missing target is also repaired cleanly.
    target.unlink()
    target.symlink_to(tmp_path / "missing-target")
    assert lifecycle.doctor(fix=False)[0].healthy is False
    repaired_link = lifecycle.doctor(fix=True)
    assert repaired_link[0].healthy is True
    assert target.resolve() == pkg.resolve()

    # Copy target with local edits must never be overwritten by doctor --fix.
    lifecycle.uninstall("skill", "foo", scope="global", platform_ids=["codex"])
    copied = lifecycle.install(
        "skill", "foo", "1.1.0", platform_ids=["codex"], scope="global", method="copy"
    )
    (copied.path / "local.txt").write_text("custom", encoding="utf-8")
    after_copy_fix = lifecycle.doctor(fix=True)
    assert after_copy_fix[0].healthy is False
    assert (copied.path / "local.txt").read_text(encoding="utf-8") == "custom"

    # Missing copy target is restored when package is intact.
    shutil.rmtree(copied.path)
    restored = lifecycle.doctor(fix=True)
    assert restored[0].healthy is True
    assert (copied.path / "SKILL.md").is_file()


def test_project_update_uses_recorded_or_explicit_project_root(
    lifecycle, project_root, other_project_root
):
    first = lifecycle.install(
        "skill",
        "foo",
        "1.0.0",
        platform_ids=["codex"],
        scope="project",
        project_root=project_root,
        method="symlink",
    )
    assert first.targets[0].project_root == project_root.resolve()

    updated_first = lifecycle.update("skill", "foo", scope="project")
    assert updated_first.version == "1.1.0"

    lifecycle.install(
        "skill",
        "foo",
        "1.0.0",
        platform_ids=["codex"],
        scope="project",
        project_root=other_project_root,
        method="symlink",
    )
    with pytest.raises(LifecycleError, match="--project-root"):
        lifecycle.update("skill", "foo", scope="project")

    updated_second = lifecycle.update(
        "skill", "foo", scope="project", project_root=other_project_root
    )
    assert updated_second.version == "1.1.0"
    assert (
        updated_second.project_id
        == lifecycle.state.get_target(
            "skill", "foo", "project", updated_second.project_id, "agents"
        ).project_id
    )
