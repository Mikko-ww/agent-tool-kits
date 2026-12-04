from pathlib import Path

from ruamel.yaml import YAML

from scripts.package_asset import package_asset
from scripts.skill_names import is_vault_skill_name

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_vault_skills_match_collection_and_can_be_packaged(tmp_path):
    yaml = YAML(typ="safe", pure=True)
    profile = yaml.load((REPO_ROOT / "profiles/global.yaml").read_text(encoding="utf-8"))
    registered = {name for name, entry in profile["assets"].items() if entry["kind"] == "skill"}
    directories = {path.name for path in (REPO_ROOT / "skills").iterdir() if path.is_dir()}

    assert registered == directories
    assert all(is_vault_skill_name(name) for name in registered)
    for name in sorted(registered):
        skill_file = REPO_ROOT / "skills" / name / "SKILL.md"
        header = skill_file.read_text(encoding="utf-8").removeprefix("---\n").split("\n---\n", 1)[0]
        metadata = yaml.load(header)
        version = metadata["metadata"]["version"]
        assert package_asset("skill", name, version, REPO_ROOT, tmp_path).is_file()


def test_registered_plugins_can_be_packaged_with_their_bundled_skills(tmp_path):
    yaml = YAML(typ="safe", pure=True)
    profile = yaml.load((REPO_ROOT / "profiles/global.yaml").read_text(encoding="utf-8"))
    for name, entry in profile["assets"].items():
        if entry["kind"] != "plugin":
            continue
        manifest_path = REPO_ROOT / "plugins" / name / "plugin.yaml"
        manifest = yaml.load(manifest_path.read_text(encoding="utf-8"))
        assert package_asset("plugin", name, manifest["version"], REPO_ROOT, tmp_path).is_file()


def test_project_skill_links_use_the_vault_name():
    vault = REPO_ROOT / "skills"
    for link in (REPO_ROOT / ".agents/skills").iterdir():
        if link.is_symlink() and link.resolve().parent == vault:
            assert link.name == link.resolve().name
            assert (link / "SKILL.md").is_file()
