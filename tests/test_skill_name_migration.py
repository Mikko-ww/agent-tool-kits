import io
import json
import shutil
import tarfile
from dataclasses import replace
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from atkits import cli
from atkits.installers import Installer
from atkits.migration import RENAMES, SkillNameMigration
from atkits.models import AssetVersion, InstallTarget
from atkits.packages import PackageStore, sha256_file
from atkits.platforms import project_id
from atkits.state import StateStore

OLD = "character-design"
NEW = RENAMES[OLD]
VERSION = "0.1.0"


@pytest.fixture
def setup_migration(home, monkeypatch, tmp_path):
    fake_home = tmp_path / "user"
    fake_home.mkdir()
    env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(cli, "_current_os_name", lambda: "linux")
    archive = tmp_path / "skill.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, data in {
            "SKILL.md": f"---\nname: {NEW}\nmetadata:\n  version: {VERSION}\n---\n",
            "reference.txt": "untouched\n",
        }.items():
            payload = data.encode()
            member = tarfile.TarInfo(f"{NEW}/{name}")
            member.size = len(payload)
            tar.addfile(member, io.BytesIO(payload))
    asset = AssetVersion("skill", NEW, VERSION, 101, archive.name, sha256_file(archive))
    catalog = {
        "schema_version": 1,
        "skills": {
            NEW: {
                "versions": {
                    VERSION: {
                        "asset_id": asset.asset_id,
                        "archive": asset.archive,
                        "sha256": asset.sha256,
                    }
                }
            }
        },
    }
    home.catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    requests = []

    def download(asset_id, destination):
        requests.append(asset_id)
        shutil.copyfile(archive, destination)

    state = StateStore(home)
    package = home.packages_path / "skills" / OLD / VERSION
    package.mkdir(parents=True)
    (package / "SKILL.md").write_text(
        f"---\nname: {OLD}\nmetadata:\n  version: {VERSION}\n---\n", encoding="utf-8"
    )

    def installed(
        *,
        project=None,
        target_id="shared-agents",
        folder=".agents/skills",
        consumers=("codex", "cursor"),
        method="symlink",
    ):
        old = InstallTarget(
            kind="skill",
            name=OLD,
            scope="project" if project else "global",
            project_id=project_id(project) if project else None,
            version=VERSION,
            target_id=target_id,
            path=(project or fake_home) / folder / OLD,
            strategy=method,
            consumers=consumers,
            package_path=package,
            artifact_sha256="0" * 64,
        )
        if method == "editable":
            old = replace(old, source_path=package, version=None, package_path=None)
        old = Installer(home).install(old, package)
        state.put(old)
        return old

    return SimpleNamespace(
        home=home,
        fake_home=fake_home,
        state=state,
        migration=SkillNameMigration(home, os_name="linux", env=env),
        store=PackageStore(home, download_asset=download),
        asset=asset,
        catalog=catalog,
        requests=requests,
        download=download,
        installed=installed,
    )


def test_dry_run_without_state_never_creates_home(tmp_path, monkeypatch):
    unopened = tmp_path / "nonexistent-atkits"
    monkeypatch.setenv("ATKITS_HOME", str(unopened))
    result = CliRunner().invoke(cli.app, ["migrate", "skill-names", "--dry-run"])
    assert result.exit_code == 0
    assert not unopened.exists()


@pytest.mark.parametrize("mode", ["dry-run", "declined", "non-interactive"])
def test_preview_or_no_confirmation_never_mutates(setup_migration, monkeypatch, mode):
    fx = setup_migration
    old = fx.installed()
    before = fx.home.state_path.read_bytes()
    monkeypatch.setattr(cli, "_build_runtime", lambda: pytest.fail("preview built write runtime"))
    monkeypatch.setattr(cli, "_has_interactive_terminal", lambda: mode == "declined")
    args = ["migrate", "skill-names"] + (["--dry-run"] if mode == "dry-run" else [])
    result = CliRunner().invoke(cli.app, args, input="n\n", env={"COLUMNS": "150"})
    assert result.exit_code == (2 if mode == "non-interactive" else 0), result.output
    assert NEW in result.output
    assert "codex, cursor" in result.output
    assert old.path.is_symlink() and not old.path.with_name(NEW).exists()
    assert fx.home.state_path.read_bytes() == before
    assert fx.requests == []


def test_cli_confirmation_then_keep_old_and_complete(setup_migration, monkeypatch):
    fx = setup_migration
    old = fx.installed()
    runtime = SimpleNamespace(
        registry=SimpleNamespace(github=SimpleNamespace(download_asset=fx.download))
    )
    monkeypatch.setattr(cli, "_build_runtime", lambda: runtime)
    monkeypatch.setattr(cli, "_has_interactive_terminal", lambda: True)
    runner = CliRunner()
    result = runner.invoke(cli.app, ["migrate", "skill-names", "--keep-old"], input="y\n")
    assert result.exit_code == 0, (result.output, result.exception)
    assert old.path.is_symlink() and old.path.with_name(NEW).is_symlink()
    result = runner.invoke(cli.app, ["migrate", "skill-names"], input="y\n")
    assert result.exit_code == 0, (result.output, result.exception)
    assert not old.path.is_symlink() and old.path.with_name(NEW).is_symlink()
    assert fx.migration.plan() == {}
    assert fx.requests == [101, 101]


def test_migrate_globals_and_two_projects_without_expanding_paths(
    setup_migration, project_root, other_project_root
):
    fx = setup_migration
    old = [
        fx.installed(),
        fx.installed(project=project_root, method="copy"),
        fx.installed(project=other_project_root, consumers=("codex",)),
    ]
    plan = fx.migration.plan()
    assert len(plan) == 3
    assert {item.project_root for group in plan.values() for item in group} == {
        None,
        project_root,
        other_project_root,
    }
    results = fx.migration.apply(plan, fx.store)
    assert [result.status for result in results] == ["migrated"] * 3
    assert {
        (record.path, record.scope, record.project_id, record.strategy, record.consumers)
        for record in fx.state.all()
    } == {
        (
            record.path.with_name(NEW),
            record.scope,
            record.project_id,
            record.strategy,
            record.consumers,
        )
        for record in old
    }
    assert not any(record.path.exists() or record.path.is_symlink() for record in old)
    assert not (project_root / ".cursor/skills" / NEW).exists()
    assert any(fx.home.backup_path.glob(f"*/{OLD}/SKILL.md"))
    assert (old[0].package_path / "SKILL.md").exists()


def test_edited_copy_and_occupied_path_are_not_replaced(setup_migration, project_root):
    fx = setup_migration
    old = fx.installed(method="copy")
    (old.path / "local-edit.txt").write_text("local", encoding="utf-8")
    project_old = fx.installed(project=project_root, method="copy")
    dest = project_old.path.with_name(NEW)
    dest.mkdir()
    (dest / "owner.txt").write_text("unmanaged", encoding="utf-8")
    plan = fx.migration.plan()
    reasons = [item.blocked for group in plan.values() for item in group]
    assert any("已被修改" in reason for reason in reasons)
    assert any("已占用" in reason for reason in reasons)
    assert fx.migration.apply(plan, fx.store) == []
    assert fx.requests == []
    assert (old.path / "local-edit.txt").exists() and (dest / "owner.txt").exists()


def test_editable_and_missing_exact_version_are_skipped(setup_migration, project_root):
    fx = setup_migration
    fx.installed(method="editable")
    published = fx.installed(project=project_root)
    fx.state.put(replace(published, version="0.2.0"))
    reasons = [item.blocked for group in fx.migration.plan().values() for item in group]
    assert any("editable" in reason for reason in reasons)
    assert any("同版本" in reason for reason in reasons)


def test_unregistered_project_root_is_not_guessed(setup_migration, project_root):
    fx = setup_migration
    old = fx.installed(project=project_root)
    fx.state.remove(old.kind, old.name, old.scope, old.project_id, old.target_id)
    fx.state.put(replace(old, project_id="unknown"))
    (item,) = next(iter(fx.migration.plan().values()))
    assert "--project-root" in item.blocked
    assert old.path.is_symlink()


def test_stale_catalog_after_confirmation_aborts_before_writes(setup_migration):
    fx = setup_migration
    old = fx.installed()
    plan = fx.migration.plan()
    catalog = fx.catalog
    catalog["skills"][NEW]["versions"][VERSION]["sha256"] = "f" * 64
    fx.home.catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    (result,) = fx.migration.apply(plan, fx.store)
    assert "已变化" in result.detail
    assert not fx.requests and old.path.is_symlink()


def test_all_targets_keep_old_if_second_install_fails(setup_migration, monkeypatch, project_root):
    fx = setup_migration
    shared = fx.installed(project=project_root, method="copy")
    primary = fx.installed(
        project=project_root,
        target_id="z-cursor",
        folder=".cursor/skills",
        consumers=("cursor",),
        method="copy",
    )
    original = fx.migration.installer.install

    def fail_second(record, package, **kwargs):
        if record.path == primary.path.with_name(NEW):
            raise OSError("simulated error")
        return original(record, package, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(fx.migration.installer, "install", fail_second)
        results = fx.migration.apply(fx.migration.plan(), fx.store)
        assert [result.status for result in results] == ["incomplete", "incomplete"]
        assert shared.path.is_dir() and primary.path.is_dir()
        assert shared.path.with_name(NEW).is_dir()
    results = fx.migration.apply(fx.migration.plan(), fx.store)
    assert [result.status for result in results] == ["migrated", "migrated"]
    assert not shared.path.exists() and not primary.path.exists()


def test_tampered_cached_package_does_not_remove_old(setup_migration):
    fx = setup_migration
    old = fx.installed()
    cached = fx.store.ensure(fx.asset)
    (cached / "reference.txt").write_text("changed", encoding="utf-8")
    (result,) = fx.migration.apply(fx.migration.plan(), fx.store)
    assert result.status == "incomplete" and "cached package content" in result.detail
    assert old.path.is_symlink() and not old.path.with_name(NEW).exists()


def test_target_that_appears_during_install_is_not_overwritten(setup_migration, monkeypatch):
    fx = setup_migration
    old = fx.installed(method="copy")
    original = fx.migration.installer.install

    def create_conflict(record, package, **kwargs):
        record.path.mkdir()
        (record.path / "owner.txt").write_text("keep me", encoding="utf-8")
        return original(record, package, **kwargs)

    monkeypatch.setattr(fx.migration.installer, "install", create_conflict)
    (result,) = fx.migration.apply(fx.migration.plan(), fx.store)
    assert result.status == "incomplete"
    assert (old.path.with_name(NEW) / "owner.txt").read_text() == "keep me"
    assert old.path.is_dir() and fx.state.all() == [old]


def test_resume_if_old_link_was_removed_before_state_write(setup_migration):
    fx = setup_migration
    old = fx.installed()
    (kept,) = fx.migration.apply(fx.migration.plan(), fx.store, keep_old=True)
    assert kept.status == "kept"
    old.path.unlink()
    (result,) = fx.migration.apply(fx.migration.plan(), fx.store)
    assert result.status == "migrated"
    assert [record.name for record in fx.state.all()] == [NEW]


def test_bad_archive_does_not_remove_old(setup_migration):
    fx = setup_migration
    old = fx.installed()

    def download(_asset_id, destination):
        destination.write_bytes(b"wrong bytes")

    (result,) = fx.migration.apply(
        fx.migration.plan(), PackageStore(fx.home, download_asset=download)
    )
    assert result.status == "incomplete" and "sha256 mismatch" in result.detail
    assert old.path.is_symlink() and not old.path.with_name(NEW).exists()
