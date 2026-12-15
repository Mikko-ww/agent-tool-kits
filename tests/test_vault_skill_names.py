import json
from pathlib import Path

from ruamel.yaml import YAML
from semver import Version

from scripts.package_asset import package_asset
from scripts.skill_names import is_vault_skill_name

REPO_ROOT = Path(__file__).resolve().parents[1]
_SKILL_FRONTMATTER_KEYS = {"name", "description", "metadata"}
_PLUGIN_PLATFORM_MANIFESTS = (
    ".claude-plugin/plugin.json",
    ".codex-plugin/plugin.json",
    ".cursor-plugin/plugin.json",
)


def _load_skill_frontmatter(skill_file: Path) -> dict[str, object]:
    yaml = YAML(typ="safe", pure=True)
    header = skill_file.read_text(encoding="utf-8").removeprefix("---\n").split("\n---\n", 1)[0]
    data = yaml.load(header)
    assert isinstance(data, dict)
    return data


def test_vault_skills_match_collection_and_can_be_packaged(tmp_path):
    yaml = YAML(typ="safe", pure=True)
    profile = yaml.load((REPO_ROOT / "profiles/global.yaml").read_text(encoding="utf-8"))
    registered = {name for name, entry in profile["assets"].items() if entry["kind"] == "skill"}
    directories = {path.name for path in (REPO_ROOT / "skills").iterdir() if path.is_dir()}

    assert registered == directories
    assert all(is_vault_skill_name(name) for name in registered)
    for name in sorted(registered):
        skill_file = REPO_ROOT / "skills" / name / "SKILL.md"
        metadata = _load_skill_frontmatter(skill_file)
        version = metadata["metadata"]["version"]
        assert package_asset("skill", name, version, REPO_ROOT, tmp_path).is_file()


def test_vault_skills_follow_intake_frontmatter_and_clean_tree():
    for skill_dir in sorted((REPO_ROOT / "skills").iterdir()):
        if not skill_dir.is_dir():
            continue
        frontmatter = _load_skill_frontmatter(skill_dir / "SKILL.md")
        assert set(frontmatter.keys()) == _SKILL_FRONTMATTER_KEYS
        assert frontmatter["name"] == skill_dir.name
        assert isinstance(frontmatter["description"], str) and frontmatter["description"].strip()
        meta = frontmatter["metadata"]
        assert isinstance(meta, dict)
        Version.parse(str(meta["version"]))
        assert not any(path.is_symlink() for path in skill_dir.rglob("*"))


def test_registered_plugins_can_be_packaged_with_their_bundled_skills(tmp_path):
    yaml = YAML(typ="safe", pure=True)
    profile = yaml.load((REPO_ROOT / "profiles/global.yaml").read_text(encoding="utf-8"))
    for name, entry in profile["assets"].items():
        if entry["kind"] != "plugin":
            continue
        plugin_dir = REPO_ROOT / "plugins" / name
        manifest_path = plugin_dir / "plugin.yaml"
        manifest = yaml.load(manifest_path.read_text(encoding="utf-8"))
        Version.parse(str(manifest["version"]))
        assert not any(path.is_symlink() for path in plugin_dir.rglob("*"))
        for rel in _PLUGIN_PLATFORM_MANIFESTS:
            platform_manifest = plugin_dir / rel
            if not platform_manifest.is_file():
                continue
            data = json.loads(platform_manifest.read_text(encoding="utf-8"))
            for field in ("name", "version", "description", "skills"):
                assert data.get(field) == manifest.get(field), (
                    f"{platform_manifest} field {field!r} out of sync with plugin.yaml"
                )
        assert package_asset("plugin", name, manifest["version"], REPO_ROOT, tmp_path).is_file()


def test_external_favorites_have_valid_sources_and_descriptions():
    yaml = YAML(typ="safe", pure=True)
    favorites = yaml.load((REPO_ROOT / "favorites.yaml").read_text(encoding="utf-8"))
    external = favorites.get("external_skills")
    assert isinstance(external, dict) and external
    for name, entry in external.items():
        assert isinstance(entry, dict), f"external skill {name} must be an object"
        assert isinstance(entry.get("source"), str) and entry["source"].strip()
        assert isinstance(entry.get("description"), str) and entry["description"].strip()


def test_project_skill_links_use_the_vault_name():
    vault = REPO_ROOT / "skills"
    for link in (REPO_ROOT / ".agents/skills").iterdir():
        if link.is_symlink() and link.resolve().parent == vault:
            assert link.name == link.resolve().name
            assert (link / "SKILL.md").is_file()
