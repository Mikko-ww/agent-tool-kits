import dataclasses
import hashlib
import io
import json
import shutil
import tarfile
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import pytest

from atkits.github import GitHubNetworkError
from atkits.home import AtkitsHome
from atkits.models import AssetVersion, Catalog, InstallTarget, RegistryError
from atkits.packages import PackageError, PackageStore
from atkits.registry import RegistryClient


def _create_archive(path: Path, entries: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as archive:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return path


@pytest.fixture
def catalog_data() -> dict[str, object]:
    return {
        "schema_version": 1,
        "skills": {
            "foo": {
                "latest": "1.1.0",
                "versions": {
                    "1.0.0": {
                        "asset_id": 10001,
                        "archive": "foo-1.0.0.tar.gz",
                        "sha256": "0" * 64,
                    },
                    "1.1.0": {
                        "asset_id": 10002,
                        "archive": "foo-1.1.0.tar.gz",
                        "sha256": "1" * 64,
                    },
                    "1.2.0-beta.1": {
                        "asset_id": 10003,
                        "archive": "foo-1.2.0-beta.1.tar.gz",
                        "sha256": "2" * 64,
                    },
                },
            }
        },
        "external_skills": {
            "pdf": {"source": "openai/skills"},
        },
        "collection": {
            "presets": {
                "daily-coding": {
                    "scope": "global",
                    "platforms": ["codex", "cursor"],
                    "method": "symlink",
                }
            }
        },
    }


@pytest.fixture
def catalog(catalog_data: dict[str, object]) -> Catalog:
    return Catalog(catalog_data)


@pytest.fixture
def install_target() -> InstallTarget:
    return InstallTarget(
        kind="skill",
        name="foo",
        scope="global",
        project_id=None,
        version="1.1.0",
        target_id="agents",
        path=Path("/home/user/.agents/skills/foo"),
        strategy="symlink",
        consumers=("codex",),
        package_path=Path("packages/skills/foo/1.1.0"),
        artifact_sha256="1" * 64,
        content_sha256="2" * 64,
    )


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AtkitsHome:
    root = tmp_path / "atkits"
    monkeypatch.setenv("ATKITS_HOME", str(root))
    result = AtkitsHome.discover()
    result.ensure_layout()
    return result


@pytest.fixture
def project_install_target(install_target: InstallTarget) -> InstallTarget:
    return dataclasses.replace(
        install_target,
        scope="project",
        project_id="a" * 64,
        path=Path("/tmp/project-a/.agents/skills/foo"),
    )


@pytest.fixture
def other_project_install_target(install_target: InstallTarget) -> InstallTarget:
    return dataclasses.replace(
        install_target,
        scope="project",
        project_id="b" * 64,
        path=Path("/tmp/project-b/.agents/skills/foo"),
    )


class FakeHTTPServer:
    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, bytes, dict[str, str]]] = {}
        self.requests: list[dict[str, object]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeHTTPHandler)
        self._server.fake = self  # type: ignore[attr-defined]
        self._thread = Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def set_route(
        self, path: str, status: int, body: bytes, headers: dict[str, str] | None = None
    ) -> None:
        self.routes[path] = (status, body, headers or {})

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class _FakeHTTPHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        server = self.server.fake  # type: ignore[attr-defined]
        headers = {key: value for key, value in self.headers.items()}
        server.requests.append(
            SimpleNamespace(method=self.command, path=self.path, headers=headers)
        )
        route = server.routes.get(self.path)
        if route is None:
            self.send_response(404)
            self.end_headers()
            return
        status, body, extra_headers = route
        self.send_response(status)
        for key, value in extra_headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture
def http_server(catalog_data: dict[str, object]) -> Iterator[FakeHTTPServer]:
    server = FakeHTTPServer()
    server.set_route(
        "/repos/owner/repo/releases/assets/42",
        302,
        b"",
        {"Location": f"http://localhost:{server._server.server_address[1]}/asset-download"},
    )
    server.set_route("/asset-download", 200, b"asset-content")
    server.set_route(
        "/repos/owner/repo/releases/assets/52",
        200,
        json.dumps(catalog_data).encode(),
        {"Content-Type": "application/json"},
    )
    server.set_route(
        "/repos/owner/repo/releases/tags/registry",
        200,
        json.dumps({"assets": [{"id": 52, "name": "catalog.json"}]}).encode(),
        {"Content-Type": "application/json"},
    )
    server.start()
    try:
        yield server
    finally:
        server.stop()


class FakeGitHubClient:
    def __init__(self, release: dict[str, object], catalog_text: str) -> None:
        self.release = release
        self.catalog_text = catalog_text
        self.offline = False

    def set_offline(self, value: bool) -> None:
        self.offline = value

    def get_release_by_tag(self, tag: str) -> dict[str, object]:
        if self.offline:
            raise GitHubNetworkError("offline")
        return self.release

    def download_asset(self, asset_id: int, destination: Path) -> None:
        if self.offline:
            raise GitHubNetworkError("offline")
        destination.write_text(self.catalog_text, encoding="utf-8")


class FakeRegistryClient(RegistryClient):
    def set_offline(self, value: bool) -> None:
        self.github.offline = value


@pytest.fixture
def fake_registry(home: AtkitsHome, catalog_data: dict[str, object]) -> FakeRegistryClient:
    catalog_text = json.dumps(catalog_data)
    home.catalog_path.parent.mkdir(parents=True, exist_ok=True)
    home.catalog_path.write_text(catalog_text, encoding="utf-8")
    release = {"assets": [{"id": 42, "name": "catalog.json"}]}
    return FakeRegistryClient(home, FakeGitHubClient(release, catalog_text))


@pytest.fixture
def package_store(home: AtkitsHome) -> PackageStore:
    return PackageStore(home)


@pytest.fixture
def valid_archive(tmp_path: Path) -> Path:
    return _create_archive(
        tmp_path / "foo-1.1.0.tar.gz",
        {
            "foo/SKILL.md": (
                b"---\n"
                b"name: foo\n"
                b"description: test skill\n"
                b"metadata:\n"
                b"  version: 1.1.0\n"
                b"---\n"
                b"# foo\n"
            )
        },
    )


@pytest.fixture
def asset(valid_archive: Path) -> AssetVersion:
    digest = hashlib.sha256(valid_archive.read_bytes()).hexdigest()
    return AssetVersion(
        kind="skill",
        name="foo",
        version="1.1.0",
        asset_id=10002,
        archive="foo-1.1.0.tar.gz",
        sha256=digest,
    )


@pytest.fixture
def write_valid_archive(valid_archive: Path) -> Callable[[AssetVersion], Path]:
    return lambda _asset: valid_archive


@pytest.fixture
def write_corrupted_archive(tmp_path: Path) -> Callable[[AssetVersion], Path]:
    path = tmp_path / "corrupted.tar.gz"
    path.write_bytes(b"not really a tarball")
    return lambda _asset: path


@pytest.fixture
def malicious_archive(tmp_path: Path) -> Path:
    return _create_archive(tmp_path / "malicious.tar.gz", {"../evil.txt": b"bad"})


@pytest.fixture
def symlink_archive(tmp_path: Path) -> Path:
    path = tmp_path / "symlink.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo("foo/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        archive.addfile(info)
    return path


@pytest.fixture
def wrong_version_archive(tmp_path: Path) -> Path:
    return _create_archive(
        tmp_path / "wrong.tar.gz",
        {
            "foo/SKILL.md": (
                b"---\nname: foo\ndescription: test skill\nmetadata:\n  version: 1.0.0\n---\n"
            )
        },
    )


@pytest.fixture
def wrong_asset(valid_archive: Path) -> AssetVersion:
    digest = hashlib.sha256(valid_archive.read_bytes()).hexdigest()
    return AssetVersion(
        kind="skill",
        name="foo",
        version="9.9.9",
        asset_id=10099,
        archive="foo-9.9.9.tar.gz",
        sha256=digest,
    )


@pytest.fixture
def platform_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    cwd = tmp_path / "project"
    xdg_config = tmp_path / "xdg"
    home.mkdir()
    cwd.mkdir()
    xdg_config.mkdir()
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(xdg_config),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "CODEX_HOME": str(home / ".codex"),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    registry = {
        "schema_version": 1,
        "platforms": [
            {
                "id": "codex",
                "display_name": "Codex",
                "project_paths": [
                    {"id": "agents", "template": ".agents/skills", "role": "primary"}
                ],
                "global_paths": [
                    {"id": "agents", "template": "$HOME/.agents/skills", "role": "primary"}
                ],
                "detect": [{"type": "path", "template": "$HOME/.codex"}],
            },
            {
                "id": "cursor",
                "display_name": "Cursor",
                "project_paths": [
                    {"id": "agents", "template": ".agents/skills", "role": "shared"},
                    {"id": "cursor", "template": ".cursor/skills", "role": "primary"},
                ],
                "global_paths": [
                    {"id": "agents", "template": "$HOME/.agents/skills", "role": "shared"},
                    {"id": "cursor", "template": "$HOME/.cursor/skills", "role": "primary"},
                ],
                "detect": [{"type": "path", "template": "$HOME/.cursor"}],
            },
            {
                "id": "opencode",
                "display_name": "OpenCode",
                "project_paths": [
                    {"id": "agents", "template": ".agents/skills", "role": "shared"},
                    {"id": "opencode", "template": ".opencode/skills", "role": "primary"},
                ],
                "global_paths": [
                    {
                        "id": "agents",
                        "template": "$HOME/.agents/skills",
                        "role": "compatibility",
                    },
                    {
                        "id": "opencode",
                        "template": "$XDG_CONFIG_HOME/opencode/skills",
                        "role": "primary",
                    },
                ],
                "detect": [{"type": "path", "template": "$XDG_CONFIG_HOME/opencode"}],
            },
            {
                "id": "example-windows-only",
                "display_name": "Example Windows Only",
                "project_paths": [
                    {"id": "example", "template": ".example/skills", "role": "primary"}
                ],
                "global_paths": [
                    {
                        "id": "example",
                        "template": "$APPDATA/example/skills",
                        "role": "primary",
                        "os": ["windows"],
                    }
                ],
                "detect": [],
            },
        ],
    }
    registry_path = tmp_path / "platform_registry.json"
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    monkeypatch.setenv("ATKITS_PLATFORM_REGISTRY", str(registry_path))
    return SimpleNamespace(
        home=home,
        cwd=cwd,
        env=env,
        xdg_config=xdg_config,
        registry_path=registry_path,
    )


@pytest.fixture
def package_dir(tmp_path: Path) -> Path:
    root = tmp_path / "package-v1"
    (root / "foo").mkdir(parents=True)
    (root / "foo/SKILL.md").write_text(
        "---\nname: foo\ndescription: test\nmetadata:\n  version: 1.0.0\n---\n",
        encoding="utf-8",
    )
    return root


@pytest.fixture
def package_v2(tmp_path: Path) -> Path:
    root = tmp_path / "package-v2"
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.yaml").write_text("name: bar\nversion: 1.1.0\n", encoding="utf-8")
    (root / "skills").mkdir()
    (root / "skills/README.md").write_text("plugin\n", encoding="utf-8")
    return root


@pytest.fixture
def installer(home: AtkitsHome):
    from atkits.installers import Installer

    return Installer(home)


@pytest.fixture
def skill_record(home: AtkitsHome, package_dir: Path, tmp_path: Path) -> InstallTarget:
    target = tmp_path / "targets" / "skill"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(package_dir.resolve())
    return InstallTarget(
        kind="skill",
        name="foo",
        scope="global",
        project_id=None,
        version="1.0.0",
        target_id="agents",
        path=target,
        strategy="symlink",
        consumers=("codex",),
        package_path=package_dir,
    )


@pytest.fixture
def shared_skill_record(home: AtkitsHome, package_dir: Path, tmp_path: Path) -> InstallTarget:
    target = tmp_path / "targets" / "shared-skill"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(package_dir.resolve())
    return InstallTarget(
        kind="skill",
        name="foo",
        scope="global",
        project_id=None,
        version="1.0.0",
        target_id="agents",
        path=target,
        strategy="symlink",
        consumers=("codex", "cursor"),
        package_path=package_dir,
    )


@pytest.fixture
def plugin_record(home: AtkitsHome, package_v2: Path, tmp_path: Path) -> InstallTarget:
    target = tmp_path / "targets" / "plugin"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(package_v2, target)
    from atkits.packages import sha256_tree

    return InstallTarget(
        kind="plugin",
        name="bar",
        scope="global",
        project_id=None,
        version="1.1.0",
        target_id="cursor",
        path=target,
        strategy="copy",
        consumers=("cursor",),
        package_path=package_v2,
        content_sha256=sha256_tree(target),
    )


@pytest.fixture
def source_repo(tmp_path: Path):
    root = tmp_path / "source-repo"
    skill_path = root / "skills" / "foo"
    skill_path.mkdir(parents=True)
    (skill_path / "SKILL.md").write_text(
        "---\nname: foo\ndescription: editable\n---\n", encoding="utf-8"
    )
    return SimpleNamespace(root=root, skill_path=skill_path)


@pytest.fixture
def editable_record(home: AtkitsHome, source_repo, tmp_path: Path) -> InstallTarget:
    target = tmp_path / "targets" / "editable"
    target.parent.mkdir(parents=True, exist_ok=True)
    return InstallTarget(
        kind="skill",
        name="foo",
        scope="editable",
        project_id=None,
        version=None,
        target_id="editable",
        path=target,
        strategy="editable",
        consumers=("codex",),
        source_path=source_repo.skill_path,
    )


class FakeRegistry:
    def __init__(self, assets: dict[tuple[str, str], dict[str, AssetVersion]]) -> None:
        self.assets = assets
        self.offline = False

    def resolve(self, kind: str, name: str, version: str | None = None) -> AssetVersion:
        if self.offline:
            raise RegistryError("offline")
        versions = self.assets.get((kind, name))
        if not versions:
            raise RegistryError(f"{kind} {name!r} not found")
        if version is None:
            stable = [
                asset for asset in versions.values() if asset.parsed_version.prerelease is None
            ]
            if not stable:
                raise RegistryError(f"{name}: no stable version")
            return max(stable, key=lambda asset: asset.parsed_version)
        try:
            return versions[version]
        except KeyError as exc:
            raise RegistryError(f"{name}@{version} not found") from exc

    def set_offline(self, value: bool) -> None:
        self.offline = value

    def remove(self, kind: str, name: str) -> None:
        self.assets.pop((kind, name), None)


class FakePackageStore:
    def __init__(
        self,
        packages: dict[tuple[str, str, str], Path],
        assets: dict[tuple[str, str, str], AssetVersion],
    ) -> None:
        self.packages = packages
        self.assets = assets
        self.package_downloads = 0

    def cached_asset(self, kind: str, name: str, version: str) -> AssetVersion | None:
        return self.assets.get((kind, name, version))

    def ensure(self, asset: AssetVersion) -> Path:
        self.package_downloads += 1
        try:
            return self.packages[(asset.kind, asset.name, asset.version)]
        except KeyError as exc:
            raise PackageError(f"missing package for {asset.name}@{asset.version}") from exc

    def path_for(self, kind: str, name: str, version: str) -> Path:
        return self.packages[(kind, name, version)]


def _make_asset(kind: str, name: str, version: str, asset_id: int) -> AssetVersion:
    return AssetVersion(
        kind=kind,
        name=name,
        version=version,
        asset_id=asset_id,
        archive=f"{name}-{version}.tar.gz",
        sha256=f"{asset_id:064d}",
    )


def _make_skill_package(root: Path, name: str, version: str) -> Path:
    package = root / f"{name}-{version}"
    (package / "SKILL.md").parent.mkdir(parents=True, exist_ok=True)
    (package / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: test\nmetadata:\n  version: {version}\n---\n",
        encoding="utf-8",
    )
    return package


def _make_plugin_package(root: Path, name: str, version: str) -> Path:
    package = root / f"{name}-{version}"
    package.mkdir(parents=True, exist_ok=True)
    (package / "plugin.yaml").write_text(f"name: {name}\nversion: {version}\n", encoding="utf-8")
    return package


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "project-a"
    root.mkdir()
    return root


@pytest.fixture
def other_project_root(tmp_path: Path) -> Path:
    root = tmp_path / "project-b"
    root.mkdir()
    return root


@pytest.fixture
def lifecycle(platform_env, home: AtkitsHome, installer, tmp_path: Path):
    from atkits.lifecycle import Lifecycle
    from atkits.state import StateStore

    package_root = tmp_path / "lifecycle-packages"
    package_root.mkdir()
    packages = {
        ("skill", "foo", "1.0.0"): _make_skill_package(package_root, "foo", "1.0.0"),
        ("skill", "foo", "1.1.0"): _make_skill_package(package_root, "foo", "1.1.0"),
        ("plugin", "bar", "1.1.0"): _make_plugin_package(package_root, "bar", "1.1.0"),
    }
    assets = {
        ("skill", "foo"): {
            "1.0.0": _make_asset("skill", "foo", "1.0.0", 1),
            "1.1.0": _make_asset("skill", "foo", "1.1.0", 2),
        },
        ("plugin", "bar"): {
            "1.1.0": _make_asset("plugin", "bar", "1.1.0", 3),
        },
    }
    fake_registry = FakeRegistry(assets)
    package_assets = {
        (asset.kind, asset.name, asset.version): asset
        for versions in assets.values()
        for asset in versions.values()
    }
    package_store = FakePackageStore(packages, package_assets)
    state = StateStore(home)
    result = Lifecycle(
        home,
        fake_registry,
        package_store,
        installer,
        state,
        os_name="darwin",
        env=platform_env.env,
    )
    result.fake_registry = fake_registry
    result.package_store = package_store
    return result


class FakeCLILifecycle:
    def __init__(self, catalog_data: dict[str, object]) -> None:
        self.catalog_data = catalog_data
        self.package_downloads = 0
        self.refresh_calls = 0
        self.has_cached_catalog = True
        self.last_request: dict[str, object] | None = None
        self.update_calls: list[tuple[str, str, str]] = []
        self.update_errors: dict[tuple[str, str], Exception] = {}
        self.fail_network = False
        self.repaired_target: Path | None = None
        self.damaged = False
        self.install_targets: list[SimpleNamespace] | None = None

    def check(self):
        if self.fail_network:
            raise GitHubNetworkError("network unavailable")
        self.refresh_calls += 1
        self.has_cached_catalog = True
        return Catalog(self.catalog_data)

    def cached_catalog(self):
        if not self.has_cached_catalog:
            return None
        return Catalog(self.catalog_data)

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
    ):
        self.last_request = {
            "kind": kind,
            "name": name,
            "version": version,
            "scope": scope,
            "platform_ids": platform_ids,
            "method": method,
            "project_root": project_root,
        }
        self.package_downloads += 1
        targets = self.install_targets or [
            SimpleNamespace(path=Path(f"/tmp/{name}"), consumers=tuple(platform_ids))
        ]
        return SimpleNamespace(
            version=version or "1.1.0",
            path=targets[0].path,
            project_id=None,
            targets=tuple(targets),
        )

    def install_editable(
        self,
        source_path: Path,
        *,
        scope: str,
        platform_ids: list[str],
        project_root: Path | None = None,
        kind: str = "skill",
    ):
        self.last_request = {
            "source_path": source_path,
            "scope": scope,
            "platform_ids": platform_ids,
            "project_root": project_root,
            "kind": kind,
        }
        return SimpleNamespace(
            version=None,
            path=Path(f"/tmp/{source_path.name}"),
            project_id=None,
        )

    def uninstall(
        self,
        kind: str,
        name: str,
        *,
        scope: str,
        platform_ids: list[str],
        project_root: Path | None = None,
    ):
        self.last_request = {
            "kind": kind,
            "name": name,
            "scope": scope,
            "platform_ids": platform_ids,
            "project_root": project_root,
        }
        return []

    def update(self, kind: str, name: str, *, scope: str, project_root: Path | None = None):
        if project_root is None:
            self.update_calls.append((kind, name, scope))
        else:
            self.update_calls.append((kind, name, scope, project_root))
        error = self.update_errors.get((kind, name))
        if error is not None:
            raise error
        try:
            latest_version = Catalog(self.catalog_data).latest(kind, name).version
        except RegistryError:
            latest_version = "1.1.0"
        return SimpleNamespace(version=latest_version, path=Path(f"/tmp/{name}"), project_id=None)

    def status(self):
        return [
            SimpleNamespace(
                record=SimpleNamespace(
                    kind="skill",
                    name="foo",
                    version="1.1.0",
                    path=Path("/tmp/foo"),
                    consumers=("codex",),
                    strategy="symlink",
                    project_id=None,
                ),
                healthy=not self.damaged,
            )
        ]

    def doctor(self, fix: bool = False):
        if fix and self.damaged:
            self.repaired_target = Path("/tmp/foo")
            self.damaged = False
        elif not fix:
            self.repaired_target = None
        return self.status()

    def damage_managed_package(self) -> None:
        self.damaged = True
        self.repaired_target = None

    def prune_cache(self) -> list[Path]:
        return []


@pytest.fixture
def fake_lifecycle(catalog_data: dict[str, object]) -> FakeCLILifecycle:
    return FakeCLILifecycle(catalog_data)


@pytest.fixture
def fake_runtime(fake_lifecycle: FakeCLILifecycle):
    return SimpleNamespace(
        home=SimpleNamespace(path=Path("/tmp/atkits")),
        registry=SimpleNamespace(),
        lifecycle=fake_lifecycle,
    )
