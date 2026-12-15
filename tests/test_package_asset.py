import tarfile
from pathlib import Path

import pytest

from scripts.package_asset import PackageAssetError, package_asset
from scripts.update_catalog import build_catalog


@pytest.fixture
def repo_with_two_skills(tmp_path: Path) -> Path:
    for name, version in [("mk-foo", "1.1.0"), ("mk-bar", "0.1.0")]:
        skill = tmp_path / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: test\nmetadata:\n  version: {version}\n---\n",
            encoding="utf-8",
        )
        (skill / "reference.md").write_text("reference\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def releases() -> list[dict[str, object]]:
    return [
        {
            "tag_name": "skill-mk-foo-v1.0.0",
            "assets": [{"id": 1, "name": "mk-foo-1.0.0.tar.gz", "sha256": "0" * 64}],
        },
        {
            "tag_name": "skill-mk-foo-v1.2.0",
            "assets": [{"id": 2, "name": "mk-foo-1.2.0.tar.gz", "sha256": "1" * 64}],
        },
        {
            "tag_name": "skill-mk-foo-v1.1.0",
            "assets": [{"id": 3, "name": "mk-foo-1.1.0.tar.gz", "sha256": "2" * 64}],
        },
        {
            "tag_name": "plugin-bar-v0.1.0",
            "assets": [{"id": 4, "name": "bar-0.1.0.tar.gz", "sha256": "3" * 64}],
        },
    ]


@pytest.fixture
def favorites() -> dict[str, object]:
    return {
        "external_skills": {
            "pdf": {"source": "openai/skills"},
        },
        "presets": {
            "daily-coding": {
                "scope": "global",
                "platforms": ["codex", "cursor"],
                "method": "symlink",
            },
        },
    }


def test_package_contains_only_selected_skill(repo_with_two_skills, tmp_path: Path):
    archive = package_asset("skill", "mk-foo", "1.1.0", repo_with_two_skills, tmp_path)
    with tarfile.open(archive) as tf:
        names = tf.getnames()
    assert "mk-foo/SKILL.md" in names
    assert "mk-foo/reference.md" in names
    assert not any(name.startswith("mk-bar/") for name in names)
    assert archive.name == "mk-foo-1.1.0.tar.gz"
    assert (tmp_path / "mk-foo-1.1.0.tar.gz.sha256").is_file()


def test_package_rejects_version_mismatch(repo_with_two_skills, tmp_path: Path):
    with pytest.raises(PackageAssetError, match="version"):
        package_asset("skill", "mk-foo", "9.9.9", repo_with_two_skills, tmp_path)


@pytest.mark.parametrize("name", ["foo", "mk-", "mk-Foo", "mk-foo--bar", "mk-" + "a" * 62])
def test_package_rejects_invalid_vault_skill_name(repo_with_two_skills, tmp_path, name):
    (repo_with_two_skills / "skills" / "mk-foo").rename(repo_with_two_skills / "skills" / name)
    with pytest.raises(PackageAssetError, match=r"must match mk-<slug>"):
        package_asset("skill", name, "1.1.0", repo_with_two_skills, tmp_path)


def test_catalog_keeps_legacy_release_out_without_remapping_it(releases, favorites):
    releases.extend(
        [
            {
                "tag_name": "skill-foo-v9.0.0",
                "assets": [{"id": 5, "name": "foo-9.0.0.tar.gz", "sha256": "4" * 64}],
            },
            {"tag_name": "skill-legacy-only-v1.0.0"},
        ]
    )
    catalog = build_catalog(releases, favorites)
    assert set(catalog["skills"]) == {"mk-foo"}
    assert catalog["skills"]["mk-foo"]["latest"] == "1.2.0"
    assert "9.0.0" not in catalog["skills"]["mk-foo"]["versions"]


def test_catalog_latest_uses_semver_precedence(releases, favorites):
    catalog = build_catalog(releases, favorites)
    assert catalog["schema_version"] == 1
    assert catalog["skills"]["mk-foo"]["latest"] == "1.2.0"
    assert set(catalog["skills"]["mk-foo"]["versions"]) == {
        "1.0.0",
        "1.1.0",
        "1.2.0",
    }
    assert catalog["plugins"]["bar"]["latest"] == "0.1.0"
    assert catalog["external_skills"]["pdf"]["source"] == "openai/skills"
    assert catalog["collection"]["presets"]["daily-coding"]["scope"] == "global"


def test_package_plugin_contains_manifest_and_skills(tmp_path: Path):
    repo = tmp_path / "repo"
    plugin = repo / "plugins" / "bar"
    skill = plugin / "skills/mk-review"
    skill.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: bar\nversion: 0.1.0\n", encoding="utf-8")
    (skill / "SKILL.md").write_text("---\nname: mk-review\n---\n", encoding="utf-8")
    archive = package_asset("plugin", "bar", "0.1.0", repo, tmp_path / "dist")
    with tarfile.open(archive) as tf:
        names = tf.getnames()
    assert "bar/plugin.yaml" in names
    assert "bar/skills/mk-review/SKILL.md" in names


@pytest.mark.parametrize(
    ("directory", "skill_name", "message"),
    [
        ("review", "review", "must match mk-<slug>"),
        ("mk-review", "mk-other", "name mismatch"),
    ],
)
def test_package_plugin_rejects_invalid_bundled_skill(
    tmp_path: Path, directory: str, skill_name: str, message: str
):
    plugin = tmp_path / "plugins" / "bar"
    skill = plugin / "bundled/skills" / directory
    skill.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text(
        "name: bar\nversion: 0.1.0\nskills: ./bundled/skills/\n", encoding="utf-8"
    )
    (skill / "SKILL.md").write_text(f"---\nname: {skill_name}\n---\n", encoding="utf-8")

    output = tmp_path / "dist"
    with pytest.raises(PackageAssetError, match=message):
        package_asset("plugin", "bar", "0.1.0", tmp_path, output)
    assert not output.exists()


def test_build_catalog_handles_cli_release():
    releases = [
        {
            "tag_name": "cli-v0.2.0",
            "assets": [{"id": 9, "name": "atkits-0.2.0-py3-none-any.whl", "sha256": "4" * 64}],
        }
    ]
    catalog = build_catalog(releases, {})
    assert catalog["cli"]["latest"] == "0.2.0"
    assert "0.2.0" in catalog["cli"]["versions"]


def test_build_catalog_accepts_github_digest_field():
    releases = [
        {
            "tag_name": "skill-mk-foo-v1.0.0",
            "assets": [{"id": 1, "name": "mk-foo.tar.gz", "digest": f"sha256:{'0' * 64}"}],
        }
    ]
    catalog = build_catalog(releases, {})
    assert catalog["skills"]["mk-foo"]["versions"]["1.0.0"]["sha256"] == "0" * 64


def test_generated_catalog_is_parseable(releases, favorites):
    from atkits.models import Catalog

    catalog = build_catalog(releases, favorites)
    parsed = Catalog(catalog)
    assert parsed.latest("skill", "mk-foo").version == "1.2.0"
    assert parsed.preset("daily-coding").platforms == ("codex", "cursor")


def test_catalog_adds_descriptions_only_to_published_assets(releases, favorites):
    from atkits.models import Catalog

    releases.append(
        {
            "tag_name": "cli-v0.2.0",
            "assets": [{"id": 9, "name": "atkits-0.2.0-py3-none-any.whl", "sha256": "4" * 64}],
        }
    )
    favorites["external_skills"]["pdf"]["description"] = "处理 PDF"
    collection = {
        "assets": {
            "mk-foo": {"kind": "skill", "description": "技能简介"},
            "bar": {"kind": "plugin", "description": "插件简介"},
            "atkits": {"kind": "cli", "description": "CLI 简介"},
            "mk-unreleased": {"kind": "skill", "description": "尚未发布"},
        }
    }
    parsed = Catalog(build_catalog(releases, favorites, collection))
    assert parsed.latest("skill", "mk-foo").description == "技能简介"
    assert parsed.latest("plugin", "bar").description == "插件简介"
    assert parsed.latest("cli", "atkits").description == "CLI 简介"
    assert parsed.external_skills()["pdf"]["description"] == "处理 PDF"
    assert parsed.names("skill") == ["mk-foo"]


def test_build_catalog_ignores_sha256_sidecar_assets():
    releases = [
        {
            "tag_name": "skill-mk-foo-v1.0.0",
            "assets": [
                {"id": 1, "name": "mk-foo-1.0.0.tar.gz", "sha256": "0" * 64},
                {"id": 2, "name": "mk-foo-1.0.0.tar.gz.sha256", "sha256": "1" * 64},
            ],
        }
    ]
    catalog = build_catalog(releases, {})
    assert catalog["skills"]["mk-foo"]["versions"]["1.0.0"]["asset_id"] == 1


def test_build_catalog_prefers_cli_wheel_over_sdist():
    releases = [
        {
            "tag_name": "cli-v0.2.0",
            "assets": [
                {"id": 1, "name": "atkits-0.2.0.tar.gz", "sha256": "0" * 64},
                {"id": 2, "name": "atkits-0.2.0-py3-none-any.whl", "sha256": "1" * 64},
            ],
        }
    ]
    catalog = build_catalog(releases, {})
    assert catalog["cli"]["versions"]["0.2.0"]["asset_id"] == 2


def test_build_catalog_handles_cli_pep440_prerelease_and_rejects_duplicate_precedence():
    from scripts.update_catalog import CatalogBuildError

    releases = [
        {
            "tag_name": "cli-v0.2.1",
            "assets": [{"id": 1, "name": "atkits-0.2.1-py3-none-any.whl", "sha256": "0" * 64}],
        },
        {
            "tag_name": "cli-v0.3.0rc1",
            "assets": [{"id": 2, "name": "atkits-0.3.0rc1-py3-none-any.whl", "sha256": "1" * 64}],
        },
    ]
    catalog = build_catalog(releases, {})
    assert catalog["cli"]["latest"] == "0.2.1"
    assert set(catalog["cli"]["versions"]) == {"0.2.1", "0.3.0rc1"}

    with pytest.raises(CatalogBuildError, match="duplicate CLI version"):
        build_catalog(
            [
                *releases,
                {
                    "tag_name": "cli-v0.2.1.0",
                    "assets": [
                        {"id": 3, "name": "atkits-0.2.1.0-py3-none-any.whl", "sha256": "2" * 64}
                    ],
                },
            ],
            {},
        )
