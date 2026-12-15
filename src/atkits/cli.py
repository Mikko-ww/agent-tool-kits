"""Platform-aware atkits command-line interface."""

from __future__ import annotations

import os
import sys
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import questionary
import typer
from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

from atkits import __version__
from atkits.external import ExternalError, ExternalInstalledItem, ExternalInstaller
from atkits.github import GitHubError, GitHubNetworkError, GitHubReleaseClient
from atkits.home import AtkitsHome
from atkits.installers import InstallConflict, Installer
from atkits.lifecycle import (
    AssetUpdateInfo,
    Lifecycle,
    LifecycleError,
    StatusReport,
    collect_outdated_groups,
    compare_record_version,
)
from atkits.migration import SkillNameMigration
from atkits.models import Catalog, RegistryError
from atkits.packages import PackageError, PackageStore
from atkits.platforms import (
    PlatformDefinition,
    PlatformError,
    detect_platforms,
    load_registry,
    normalize_platform_ids,
    project_id,
)
from atkits.registry import RegistryClient, read_cached_catalog
from atkits.self_update import SelfUpdateError, inspect_cli_update
from atkits.self_update import self_update as run_self_update
from atkits.state import StateStore

app = typer.Typer(
    help="管理私有 GitHub Releases 中的版本化 agent 技能与插件。",
    rich_markup_mode="rich",
)
cache_app = typer.Typer(help="管理本地缓存。")
app.add_typer(cache_app, name="cache")
migrate_app = typer.Typer(help="迁移已安装的受管资产。")
app.add_typer(migrate_app, name="migrate")

console = Console()
err = Console(stderr=True)


@app.callback(invoke_without_command=True)
def _main(
    ctx: typer.Context,
    version: Annotated[bool, typer.Option("--version", is_eager=True, help="显示版本")] = False,
) -> None:
    if version:
        console.print(f"atkits {__version__}")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
        raise typer.Exit()


@dataclass
class Runtime:
    home: AtkitsHome
    registry: RegistryClient
    lifecycle: Lifecycle


def _current_os_name() -> str:
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform == "win32":
        return "windows"
    return "linux"


def _token_from_env() -> str | None:
    return (
        os.environ.get("ATKITS_GITHUB_TOKEN")
        or os.environ.get("GITHUB_TOKEN")
        or os.environ.get("GH_TOKEN")
    )


def _build_runtime() -> Runtime:
    home = AtkitsHome.discover()
    home.ensure_layout()
    config = home.load_config()
    repo = config.get("registry_repo")
    if not isinstance(repo, str) or not repo:
        raise LifecycleError("请先运行 atkits init 配置 registry")
    github = GitHubReleaseClient(repo, token=_token_from_env())
    registry = RegistryClient(home, github)
    package_store = PackageStore(home, download_asset=github.download_asset)
    installer = Installer(home)
    state = StateStore(home)
    lifecycle = Lifecycle(
        home,
        registry,
        package_store,
        installer,
        state,
        os_name=_current_os_name(),
        env=os.environ,
    )
    return Runtime(home=home, registry=registry, lifecycle=lifecycle)


def _short(path: Path) -> str:
    text = str(path)
    home = str(Path.home())
    return "~" + text[len(home) :] if text.startswith(home) else text


def _split_platforms(value: str | None) -> list[str] | None:
    if value is None:
        return None
    return [item.strip() for item in value.split(",") if item.strip()]


def _has_interactive_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM") != "dumb"


def _prompt_platforms(
    registry: Mapping[str, PlatformDefinition],
    *,
    preselected: Collection[str] = (),
    detected: Collection[str] = (),
) -> list[str]:
    preselected_set = set(preselected)
    detected_set = set(detected)
    choices = [
        questionary.Choice(
            f"{definition.display_name} ({platform_id})"
            + (" [已检测]" if platform_id in detected_set else ""),
            value=platform_id,
            checked=platform_id in preselected_set,
        )
        for platform_id, definition in registry.items()
    ]
    try:
        return questionary.checkbox(
            "选择安装平台（至少一项）",
            choices=choices,
            instruction="键入名称或 ID 搜索 · ↑/↓ 移动 · 空格勾选 · 回车确认 · Ctrl+C 取消",
            validate=lambda values: bool(values) or "请至少选择一个平台",
            use_jk_keys=False,
            use_emacs_keys=False,
            use_search_filter=True,
        ).unsafe_ask()
    except (KeyboardInterrupt, EOFError):
        typer.echo("已取消安装。", err=True)
        raise typer.Exit(130) from None


def _prompt_uninstall_platforms(
    installed_platforms: list[str],
    registry: Mapping[str, PlatformDefinition],
) -> list[str]:
    choices = []
    for platform_id in installed_platforms:
        definition = registry.get(platform_id)
        label = (
            f"{definition.display_name} ({platform_id})" if definition is not None else platform_id
        )
        choices.append(questionary.Choice(label, value=platform_id))
    try:
        return questionary.checkbox(
            "选择要卸载的平台（至少一项）",
            choices=choices,
            instruction="键入名称或 ID 搜索 · ↑/↓ 移动 · 空格勾选 · 回车确认 · Ctrl+C 取消",
            validate=lambda values: bool(values) or "请至少选择一个平台",
            use_jk_keys=False,
            use_emacs_keys=False,
            use_search_filter=True,
        ).unsafe_ask()
    except (KeyboardInterrupt, EOFError):
        typer.echo("已取消卸载。", err=True)
        raise typer.Exit(130) from None


def _prompt_install_method() -> str:
    try:
        return questionary.select(
            "选择安装方式",
            choices=[
                questionary.Choice("copy（推荐；不需要创建符号链接的权限）", value="copy"),
                questionary.Choice("symlink（需要创建符号链接的权限）", value="symlink"),
            ],
            default="copy",
            instruction="↑/↓ 移动 · 回车确认 · Ctrl+C 取消",
        ).unsafe_ask()
    except (KeyboardInterrupt, EOFError):
        typer.echo("已取消安装。", err=True)
        raise typer.Exit(130) from None


def _select_install_platforms(
    platform_ids: list[str] | None,
    *,
    no_input: bool,
    all_platforms: bool,
    home: object = None,
) -> list[str]:
    registry = load_registry()
    if all_platforms:
        platform_ids = sorted(registry)
    if not platform_ids:
        if no_input or not _has_interactive_terminal():
            typer.echo("非交互安装需要提供 --platform、--preset 或 --all。", err=True)
            raise typer.Exit(2)
        if not registry:
            raise PlatformError("平台注册表没有可选平台")
        preselected: list[str] = []
        if callable(getattr(home, "load_config", None)):
            try:
                preferred = home.load_config().get("preferred_platforms")
            except (OSError, TypeError, ValueError):
                preferred = None
            if isinstance(preferred, list):
                preselected = [
                    item
                    for item in normalize_platform_ids(str(p) for p in preferred)
                    if item in registry
                ]
        detected: set[str] = set()
        if isinstance(home, AtkitsHome):
            try:
                detected = detect_platforms(_current_os_name(), os.environ, Path.home()) & set(
                    registry
                )
            except PlatformError:
                detected = set()
        if preselected or detected:
            platform_ids = _prompt_platforms(registry, preselected=preselected, detected=detected)
        else:
            platform_ids = _prompt_platforms(registry)

    platform_ids = normalize_platform_ids(platform_ids)
    unknown = [item for item in platform_ids if item not in registry]
    if unknown:
        typer.echo("未知平台：" + "、".join(map(repr, unknown)), err=True)
        typer.echo("可用平台 ID：" + ", ".join(registry), err=True)
        raise typer.Exit(2)
    return platform_ids


def _catalog_for_runtime(runtime: Runtime) -> Catalog:
    try:
        return runtime.registry.cached()
    except (AttributeError, RegistryError):
        return runtime.lifecycle.check()


def _local_catalog_for_runtime(runtime: Runtime, *, refresh: bool) -> Catalog | None:
    if refresh:
        return runtime.lifecycle.check()
    cached_catalog = getattr(runtime.lifecycle, "cached_catalog", None)
    if callable(cached_catalog):
        return cached_catalog()
    try:
        return runtime.registry.cached()
    except (AttributeError, RegistryError):
        return None


@app.command()
def init(
    registry: Annotated[str, typer.Option(help="GitHub 仓库，例如 owner/repo")],
) -> None:
    """初始化 ~/.atkits 并刷新远端 catalog。"""
    home = AtkitsHome.discover()
    home.ensure_layout()
    home.save_config({"registry_repo": registry})
    runtime = _build_runtime()
    try:
        runtime.lifecycle.check()
    except GitHubNetworkError as exc:
        err.print(f"[red]无法刷新 catalog：[/red]{exc}")
        raise typer.Exit(3) from exc
    console.print(f"[green]已初始化：[/green]{_short(home.path)}")


@app.command("list")
def list_cmd(
    remote: Annotated[bool, typer.Option("--remote", help="列出远端资产")] = False,
    details: Annotated[bool, typer.Option("--details", help="按安装路径列出本机明细")] = False,
    outdated: Annotated[
        bool, typer.Option("--outdated", help="仅列出有可用更新的本机安装")
    ] = False,
    refresh: Annotated[
        bool, typer.Option("--refresh", help="先刷新远端 catalog 再对比版本")
    ] = False,
    scope: Annotated[str | None, typer.Option(help="按作用域筛选：global/project")] = None,
    external: Annotated[
        bool, typer.Option("--external", help="扫描本机已安装的外部收藏技能")
    ] = False,
) -> None:
    """汇总本机安装与可用更新，也可查看路径明细、外部收藏或远端资产。"""
    if scope is not None and scope not in {"global", "project"}:
        raise typer.BadParameter(f"不支持的作用域：{scope!r}（可选：global、project）")
    if remote and details:
        raise typer.BadParameter("--details 只适用于本机安装，不能与 --remote 同用")
    if remote and outdated:
        raise typer.BadParameter("--outdated 只适用于本机安装，不能与 --remote 同用")
    if remote and external:
        raise typer.BadParameter("--external 只适用于本机安装，不能与 --remote 同用")
    if remote and scope is not None:
        raise typer.BadParameter("--scope 只适用于本机安装，不能与 --remote 同用")
    if external and outdated:
        raise typer.BadParameter("--external 不能与 --outdated 同用")
    if external and details:
        raise typer.BadParameter("--external 不能与 --details 同用")
    if external and scope == "project":
        raise typer.BadParameter("--external 仅支持全局扫描，不能与 --scope project 同用")

    try:
        runtime = _build_runtime()
        if remote:
            catalog = runtime.lifecycle.check()
            _render_remote_catalog(catalog)
        else:
            catalog = _local_catalog_for_runtime(runtime, refresh=refresh)
            if external:
                if catalog is None:
                    raise LifecycleError(
                        "本地尚无 catalog 缓存，请先运行 atkits check 或加上 --refresh"
                    )
                home = runtime.home.path if hasattr(runtime.home, "path") else runtime.home
                items = ExternalInstaller(
                    catalog,
                    home,
                    os_name=_current_os_name(),
                    env=os.environ,
                ).list_installed()
                _render_external_installed(items)
                _render_cli_update_hint(catalog)
                return

            if outdated and catalog is None:
                raise LifecycleError(
                    "本地尚无 catalog 缓存，请先运行 atkits check 或加上 --refresh"
                )
            reports = runtime.lifecycle.status()
            if scope is not None:
                reports = [
                    report
                    for report in reports
                    if getattr(report.record, "scope", "global") == scope
                ]
            if outdated:
                reports = [
                    report
                    for report in reports
                    if compare_record_version(report.record, catalog).outdated
                ]
                if not reports:
                    console.print("所有已安装的技能与插件均为最新版本。")
                elif details:
                    _render_local_details(reports, catalog)
                else:
                    _render_install_summary(reports, catalog)
            elif details:
                _render_local_details(reports, catalog)
            else:
                _render_install_summary(reports, catalog)

            if catalog is None:
                console.print(
                    "[dim]提示：本地尚无 catalog 缓存，"
                    "运行 atkits check 或 atkits list --refresh 获取最新版本。[/dim]"
                )
            else:
                _render_cli_update_hint(catalog)
    except GitHubNetworkError as exc:
        err.print(f"[red]网络错误：[/red]{exc}")
        raise typer.Exit(3) from exc
    except (LifecycleError, RegistryError, PlatformError) as exc:
        err.print(f"[red]错误：[/red]{exc}")
        raise typer.Exit(1) from exc


@app.command()
def check() -> None:
    """刷新远端 catalog 并汇总本机可更新项。"""
    try:
        runtime = _build_runtime()
        catalog = runtime.lifecycle.check()
        reports = runtime.lifecycle.status()
        _render_check_report(reports, catalog)
    except GitHubNetworkError as exc:
        err.print(f"[red]网络错误：[/red]{exc}")
        raise typer.Exit(3) from exc
    except (LifecycleError, RegistryError) as exc:
        err.print(f"[red]错误：[/red]{exc}")
        raise typer.Exit(1) from exc


@app.command()
def status() -> None:
    """检查本机安装健康状态。"""
    runtime = _build_runtime()
    reports = runtime.lifecycle.status()
    _render_status(reports)


@migrate_app.command("skill-names")
def migrate_skill_names(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="仅预览，不写入或下载")] = False,
    keep_old: Annotated[bool, typer.Option("--keep-old", help="安装验证后仍保留旧名")] = False,
    project_root: Annotated[
        list[Path] | None, typer.Option("--project-root", help="补充项目根目录，可重复指定")
    ] = None,
) -> None:
    """预览并交互确认后，将受管旧名技能迁移到 mk- 名称。"""
    home = AtkitsHome.discover()
    migration = SkillNameMigration(
        home, os_name=_current_os_name(), env=os.environ, project_roots=project_root or ()
    )
    try:
        plan = migration.plan()
    except (OSError, RuntimeError, ValueError) as exc:
        err.print(Text(f"无法生成迁移预览：{exc}"))
        raise typer.Exit(1) from exc
    if not plan:
        console.print("没有找到需要迁移的受管旧名技能。")
        return

    table = Table(title="旧名技能迁移预览", box=box.SIMPLE)
    for column in ("旧名 → 新名", "版本", "安装范围", "平台 / 方式", "物理路径", "计划"):
        table.add_column(column, overflow="fold")
    ready = 0
    for group in plan.values():
        for item in group:
            old = item.old
            action = item.blocked
            if action is None:
                ready += 1
                action = ("复用并验证" if item.existing else "安装并验证") + (
                    "；保留旧名" if keep_old else "；成功后卸载旧名"
                )
            table.add_row(
                Text(f"{old.name} → {item.new_path.name}"),
                Text(old.version or "—"),
                Text(
                    str(item.project_root or "项目根目录未核实")
                    if old.scope == "project"
                    else old.scope
                ),
                Text(f"{', '.join(old.consumers)} / {old.strategy}"),
                Text(f"{old.path}\n→ {item.new_path}"),
                Text(action),
            )
    console.print(table)
    if dry_run or not ready:
        return
    if not _has_interactive_terminal():
        err.print("实际迁移必须在交互终端确认；非交互环境请使用 --dry-run。")
        raise typer.Exit(2)
    if not typer.confirm(f"执行预览中可迁移的 {ready} 个目标？", default=False):
        console.print("已取消，未改动安装。")
        return

    try:
        runtime = _build_runtime()
        store = PackageStore(home, download_asset=runtime.registry.github.download_asset)
        results = migration.apply(plan, store, keep_old=keep_old)
    except (OSError, RuntimeError, ValueError, GitHubError) as exc:
        err.print(Text(f"迁移未完成：{exc}"))
        raise typer.Exit(1) from exc

    failed = False
    for result in results:
        if result.status == "incomplete":
            failed = True
            err.print(Text(f"未完成 {result.item.old.path}：{result.detail}"))
        else:
            label = "已安装验证（保留旧名）" if result.status == "kept" else "已迁移"
            console.print(Text(f"{label}：{result.item.new_path}"))
    console.print("请更新项目文档或快捷方式里的技能调用名；本命令不会修改这些文件。")
    if failed:
        raise typer.Exit(1)


@app.command()
def install(
    name: Annotated[str, typer.Argument(help="资产名，可写 name@version")],
    kind: Annotated[str | None, typer.Option(help="资产类型：skill/plugin（默认自动识别）")] = None,
    version: Annotated[str | None, typer.Option(help="指定版本")] = None,
    scope: Annotated[str, typer.Option(help="global/project")] = "global",
    platform: Annotated[str | None, typer.Option(help="平台，逗号分隔")] = None,
    method: Annotated[
        str | None, typer.Option(help="symlink/copy；默认 symlink，Windows 交互时可选择")
    ] = None,
    preset: Annotated[str | None, typer.Option(help="使用 catalog preset")] = None,
    all_platforms: Annotated[bool, typer.Option("--all", help="安装到所有平台")] = False,
    editable: Annotated[bool, typer.Option("--editable", help="链接到本地源码目录")] = False,
    no_input: Annotated[bool, typer.Option("--no-input", help="禁用交互")] = False,
    project_root: Annotated[Path | None, typer.Option(help="项目根目录")] = None,
) -> None:
    """安装或切换到指定版本。"""
    if kind is not None and kind not in {"skill", "plugin"}:
        raise typer.BadParameter(f"不支持的资产类型：{kind!r}（可选：skill、plugin）")
    if "@" in name and version is None:
        name, parsed_version = name.rsplit("@", 1)
        version = parsed_version
    os_name = _current_os_name()
    platform_ids = _split_platforms(platform)
    try:
        runtime = _build_runtime()
        catalog = _catalog_for_runtime(runtime)
    except GitHubNetworkError as exc:
        err.print(f"[red]网络错误：[/red]{exc}")
        raise typer.Exit(3) from exc
    except (LifecycleError, RegistryError) as exc:
        err.print(f"[red]catalog 错误：[/red]{exc}")
        raise typer.Exit(1) from exc
    if preset is not None:
        try:
            preset_data = catalog.preset(preset)
        except GitHubNetworkError as exc:
            err.print(f"[red]网络错误：[/red]{exc}")
            raise typer.Exit(3) from exc
        except RegistryError as exc:
            err.print(f"[red]preset 错误：[/red]{exc}")
            raise typer.Exit(2) from exc
        scope = preset_data.scope
        platform_ids = list(preset_data.platforms)
        if os_name != "windows" or method is None:
            method = preset_data.method
    try:
        platform_ids = _select_install_platforms(
            platform_ids,
            no_input=no_input,
            all_platforms=all_platforms,
            home=runtime.home,
        )
    except PlatformError as exc:
        typer.echo(f"平台错误：{exc}", err=True)
        raise typer.Exit(2) from exc

    if not editable and kind is None and version is None and name in catalog.external_skills():
        home = runtime.home.path if hasattr(runtime.home, "path") else runtime.home
        try:
            external = ExternalInstaller(
                catalog,
                home,
                os_name=os_name,
                env=os.environ,
            ).install(name, platform_ids)
        except (ExternalError, PlatformError) as exc:
            err.print(f"[red]外部技能安装失败：[/red]{exc}")
            raise typer.Exit(1) from exc
        console.print(
            f"[green]已安装外部技能：[/green]{name} -> {_short(external.path)}"
            if external.path
            else f"[green]已安装外部技能：[/green]{name}"
        )
        return
    try:
        if editable:
            source = Path(name).expanduser().resolve()
            if kind is None:
                if (source / "plugin.yaml").is_file() and not (source / "SKILL.md").is_file():
                    resolved_kind = "plugin"
                elif (source / "SKILL.md").is_file():
                    resolved_kind = "skill"
                else:
                    err.print("[red]editable 源目录必须包含 SKILL.md 或 plugin.yaml[/red]")
                    raise typer.Exit(2)
            else:
                resolved_kind = kind
                required = "plugin.yaml" if resolved_kind == "plugin" else "SKILL.md"
                if not source.is_dir() or not (source / required).is_file():
                    err.print(f"[red]editable 源目录必须包含 {required}[/red]")
                    raise typer.Exit(2)
            if resolved_kind == "skill":
                result = runtime.lifecycle.install_editable(
                    source,
                    scope=scope,
                    platform_ids=platform_ids,
                    project_root=project_root,
                )
            else:
                result = runtime.lifecycle.install_editable(
                    source,
                    scope=scope,
                    platform_ids=platform_ids,
                    project_root=project_root,
                    kind=resolved_kind,
                )
        else:
            if kind is not None:
                resolved_kind = kind
            else:
                in_skills = name in catalog.names("skill")
                in_plugins = name in catalog.names("plugin")
                if in_skills and in_plugins:
                    raise typer.BadParameter(
                        f"catalog 中同时存在同名 skill 与 plugin {name!r}，请通过 --kind 指定"
                    )
                resolved_kind = "plugin" if in_plugins else "skill"
            if method is None:
                if os_name == "windows" and not no_input and _has_interactive_terminal():
                    method = _prompt_install_method()
                else:
                    method = "symlink"
            result = runtime.lifecycle.install(
                resolved_kind,
                name,
                version,
                scope=scope,
                platform_ids=platform_ids,
                method=method,
                project_root=project_root,
            )
    except GitHubNetworkError as exc:
        err.print(f"[red]网络错误：[/red]{exc}")
        raise typer.Exit(3) from exc
    except (
        LifecycleError,
        InstallConflict,
        PlatformError,
        RegistryError,
        PackageError,
        GitHubError,
    ) as exc:
        err.print(f"[red]安装失败：[/red]{exc}")
        raise typer.Exit(1) from exc
    targets = getattr(result, "targets", None)
    if targets and len(targets) > 1:
        console.print(
            f"[green]已安装：[/green]{resolved_kind} {name} {result.version}（{len(targets)} 个目标）"
        )
        for target in targets:
            consumers = ",".join(normalize_platform_ids(target.consumers))
            console.print(f"  {_short(target.path)} [dim]({consumers})[/dim]")
    else:
        console.print(
            f"[green]已安装：[/green]{resolved_kind} {name} {result.version} -> {_short(result.path)}"
        )
    if resolved_kind == "plugin":
        console.print(
            "[dim]提示：插件包已安装到目标目录，请在对应宿主中按插件目录或平台清单启用。[/dim]"
        )


@app.command()
def uninstall(
    name: Annotated[str, typer.Argument(help="资产名")],
    kind: Annotated[
        str | None, typer.Option(help="资产类型：skill/plugin（默认按已安装记录自动识别）")
    ] = None,
    scope: Annotated[str, typer.Option(help="global/project")] = "global",
    platform: Annotated[str | None, typer.Option(help="平台，逗号分隔")] = None,
    all_platforms: Annotated[
        bool, typer.Option("--all", help="卸载该资产的所有已安装平台")
    ] = False,
    no_input: Annotated[bool, typer.Option("--no-input", help="禁用交互")] = False,
    project_root: Annotated[Path | None, typer.Option(help="项目根目录")] = None,
) -> None:
    """卸载指定平台上的资产。"""
    if kind is not None and kind not in {"skill", "plugin"}:
        raise typer.BadParameter(f"不支持的资产类型：{kind!r}（可选：skill、plugin）")
    if scope not in {"global", "project"}:
        raise typer.BadParameter(f"不支持的作用域：{scope!r}（可选：global、project）")
    platform_ids = _split_platforms(platform)
    if platform_ids and all_platforms:
        raise typer.BadParameter("不能同时指定 --platform 和 --all")
    if scope == "project" and project_root is None:
        err.print("[red]project 作用域卸载需要指定 --project-root[/red]")
        raise typer.Exit(2)

    try:
        runtime = _build_runtime()
        reports = runtime.lifecycle.status()
        target_project_id = (
            project_id(project_root) if scope == "project" and project_root is not None else None
        )
        matched_records = [
            report.record
            for report in reports
            if report.record.name == name
            and getattr(report.record, "scope", "global") == scope
            and (
                target_project_id is None
                or getattr(report.record, "project_id", None) == target_project_id
            )
        ]
        if kind is not None:
            resolved_kind = kind
        else:
            matched_kinds = sorted({record.kind for record in matched_records})
            if len(matched_kinds) > 1:
                raise typer.BadParameter(
                    f"同时安装了同名 skill 与 plugin {name!r}，请通过 --kind 指定"
                )
            resolved_kind = matched_kinds[0] if matched_kinds else "skill"

        kind_records = [record for record in matched_records if record.kind == resolved_kind]
        installed_platforms = normalize_platform_ids(
            consumer for record in kind_records for consumer in record.consumers
        )
        if all_platforms:
            if not installed_platforms:
                raise LifecycleError(f"未找到 {resolved_kind} {name!r} 在 {scope} 的已安装平台")
            platform_ids = installed_platforms
        elif not platform_ids:
            if no_input or not _has_interactive_terminal():
                err.print("[red]请通过 --platform 或 --all 指定要卸载的平台[/red]")
                raise typer.Exit(2)
            if not installed_platforms:
                raise LifecycleError(f"未找到 {resolved_kind} {name!r} 在 {scope} 的已安装平台")
            platform_ids = _prompt_uninstall_platforms(installed_platforms, load_registry())

        runtime.lifecycle.uninstall(
            resolved_kind,
            name,
            scope=scope,
            platform_ids=normalize_platform_ids(platform_ids),
            project_root=project_root,
        )
    except (LifecycleError, InstallConflict, PlatformError) as exc:
        err.print(f"[red]卸载失败：[/red]{exc}")
        raise typer.Exit(1) from exc
    console.print(f"[green]已卸载：[/green]{resolved_kind} {name} @ {scope}")


def _resolve_update_kind(
    reports: list[StatusReport],
    name: str,
    scope: str,
    kind: str | None,
    *,
    project_id_value: str | None = None,
) -> str:
    if kind is not None:
        if kind not in {"skill", "plugin"}:
            raise typer.BadParameter(f"不支持的资产类型：{kind!r}（可选：skill、plugin）")
        return kind
    matched_kinds = sorted(
        {
            report.record.kind
            for report in reports
            if report.record.name == name
            and getattr(report.record, "scope", "global") == scope
            and (
                project_id_value is None
                or getattr(report.record, "project_id", None) == project_id_value
            )
        }
    )
    if len(matched_kinds) > 1:
        raise typer.BadParameter(f"同时安装了同名 skill 与 plugin {name!r}，请通过 --kind 指定")
    if len(matched_kinds) == 1:
        return matched_kinds[0]
    return "skill"


@app.command()
def update(
    name: Annotated[str | None, typer.Argument(help="资产名；使用 --all 时省略")] = None,
    kind: Annotated[
        str | None, typer.Option(help="资产类型：skill/plugin（默认按已安装记录自动识别）")
    ] = None,
    scope: Annotated[
        str | None,
        typer.Option(help="global/project（默认：单资产 global；--all 涵盖全局及可核实项目）"),
    ] = None,
    project_root: Annotated[Path | None, typer.Option(help="项目根目录")] = None,
    all_assets: Annotated[
        bool, typer.Option("--all", help="批量更新所有可更新的已安装资产")
    ] = False,
) -> None:
    """刷新远端 catalog 并更新资产到最新稳定版本。"""
    if all_assets and name is not None:
        raise typer.BadParameter("不能同时指定资产名和 --all")
    if not all_assets and name is None:
        raise typer.BadParameter("请指定要更新的资产名，或使用 --all 更新全部可更新资产")
    if kind is not None and kind not in {"skill", "plugin"}:
        raise typer.BadParameter(f"不支持的资产类型：{kind!r}（可选：skill、plugin）")
    if scope is not None and scope not in {"global", "project"}:
        raise typer.BadParameter(f"不支持的作用域：{scope!r}（可选：global、project）")
    if scope == "global" and project_root is not None:
        raise typer.BadParameter("--scope global 不能与 --project-root 同用")

    effective_scope = "project" if project_root is not None and scope is None else scope

    try:
        runtime = _build_runtime()
        catalog = runtime.lifecycle.check()
        reports = runtime.lifecycle.status()
        if all_assets:
            records = [report.record for report in reports]
            target_project_id = project_id(project_root) if project_root is not None else None
            groups = collect_outdated_groups(records, catalog, scope=effective_scope, kind=kind)
            if target_project_id is not None:
                groups = [group for group in groups if group.project_id == target_project_id]

            updatable: list[tuple[object, Path | None]] = []
            unresolvable_projects = []
            for group in groups:
                if group.scope == "project":
                    resolved_root = (
                        project_root.expanduser().resolve()
                        if project_root is not None
                        else group.project_root
                    )
                    if resolved_root is None:
                        unresolvable_projects.append(group)
                    else:
                        updatable.append((group, resolved_root))
                else:
                    updatable.append((group, None))

            failures = 0
            if not updatable and not unresolvable_projects:
                console.print(
                    "所有已安装的全局技能与插件均为最新版本。"
                    if effective_scope == "global"
                    else "所有已安装的技能与插件均为最新版本。"
                )
            else:
                for group, call_root in updatable:
                    try:
                        if call_root is None:
                            result = runtime.lifecycle.update(
                                group.kind, group.name, scope=group.scope
                            )
                        else:
                            result = runtime.lifecycle.update(
                                group.kind,
                                group.name,
                                scope=group.scope,
                                project_root=call_root,
                            )
                    except GitHubNetworkError:
                        raise
                    except (
                        LifecycleError,
                        InstallConflict,
                        RegistryError,
                        PackageError,
                        GitHubError,
                    ) as exc:
                        failures += 1
                        err.print(f"[red]更新失败：[/red]{group.kind} {group.name}：{exc}")
                        continue
                    prev = ", ".join(group.current_versions)
                    scope_note = (
                        f" @ {_short(call_root)}" if group.scope == "project" and call_root else ""
                    )
                    console.print(
                        f"[green]已更新：[/green]{group.kind} {group.name} "
                        f"{prev} -> {result.version}{scope_note}"
                    )
            if unresolvable_projects:
                console.print(
                    f"[yellow]提示：检测到 {len(unresolvable_projects)} 个项目级安装有新版本"
                    "但无法核实项目目录；请进入对应项目并通过 "
                    "atkits update <名称> --scope project --project-root <路径> 更新。[/yellow]"
                )
            _render_cli_update_hint(catalog)
            if failures:
                raise typer.Exit(1)
            return

        assert name is not None
        single_scope = effective_scope or "global"
        target_project_id = (
            project_id(project_root)
            if single_scope == "project" and project_root is not None
            else None
        )
        resolved_kind = _resolve_update_kind(
            reports, name, single_scope, kind, project_id_value=target_project_id
        )
        prev_versions = sorted(
            {
                report.record.version
                for report in reports
                if report.record.kind == resolved_kind
                and report.record.name == name
                and getattr(report.record, "scope", "global") == single_scope
                and (
                    target_project_id is None
                    or getattr(report.record, "project_id", None) == target_project_id
                )
                and report.record.version
            }
        )
        if project_root is None:
            result = runtime.lifecycle.update(resolved_kind, name, scope=single_scope)
        else:
            result = runtime.lifecycle.update(
                resolved_kind, name, scope=single_scope, project_root=project_root
            )
    except GitHubNetworkError as exc:
        err.print(f"[red]网络错误：[/red]{exc}")
        raise typer.Exit(3) from exc
    except (LifecycleError, InstallConflict, RegistryError, PackageError, GitHubError) as exc:
        err.print(f"[red]更新失败：[/red]{exc}")
        raise typer.Exit(1) from exc

    if prev_versions and prev_versions == [result.version]:
        console.print(f"[dim]已是最新版本：[/dim]{resolved_kind} {name} ({result.version})")
    elif prev_versions:
        console.print(
            f"[green]已更新：[/green]{resolved_kind} {name} "
            f"{', '.join(prev_versions)} -> {result.version}"
        )
    else:
        console.print(f"[green]已更新：[/green]{resolved_kind} {name} -> {result.version}")
    _render_cli_update_hint(catalog)


@app.command()
def doctor(
    fix: Annotated[bool, typer.Option("--fix", help="尝试修复受管目标")] = False,
) -> None:
    """检查环境配置并可选修复本地安装。"""
    try:
        runtime = _build_runtime()
        reports = runtime.lifecycle.doctor(fix=fix)
    except GitHubNetworkError as exc:
        err.print(f"[red]网络错误：[/red]{exc}")
        raise typer.Exit(3) from exc
    except (LifecycleError, InstallConflict, RegistryError, PackageError, GitHubError) as exc:
        err.print(f"[red]检查失败：[/red]{exc}")
        raise typer.Exit(1) from exc
    if isinstance(runtime.home, AtkitsHome):
        _render_doctor_environment(runtime.home)
    _render_status(reports)


@app.command("self-update")
def self_update_cmd() -> None:
    """更新 atkits CLI 到最新 wheel。"""
    try:
        runtime = _build_runtime()

        def downloader(asset, destination: Path) -> None:
            runtime.registry.github.download_asset(asset.asset_id, destination)

        catalog = runtime.lifecycle.check()
        version = run_self_update(uv_executable="uv", registry=catalog, downloader=downloader)
    except GitHubNetworkError as exc:
        err.print(f"[red]网络错误：[/red]{exc}")
        raise typer.Exit(3) from exc
    except (SelfUpdateError, LifecycleError, RegistryError, GitHubError) as exc:
        err.print(f"[red]自更新失败：[/red]{exc}")
        raise typer.Exit(1) from exc
    console.print(f"[green]已更新 atkits：[/green]{version}")


@cache_app.command("prune")
def cache_prune() -> None:
    """清理未被安装记录引用的版本包。"""
    runtime = _build_runtime()
    removed = runtime.lifecycle.prune_cache()
    console.print(f"[green]已清理 {len(removed)} 个版本包[/green]")


@app.command()
def platforms() -> None:
    """列出已知逻辑平台。"""
    registry = load_registry()
    table = Table(title="平台")
    table.add_column("id")
    table.add_column("名称")
    table.add_column("项目路径")
    table.add_column("全局路径")
    for platform in registry.values():
        project = ", ".join(f"{spec.id}:{spec.template}" for spec in platform.project_paths)
        global_paths = ", ".join(f"{spec.id}:{spec.template}" for spec in platform.global_paths)
        table.add_row(platform.id, platform.display_name, project, global_paths)
    console.print(table)


def _render_remote_catalog(catalog: Catalog) -> None:
    tables: list[Table] = []
    for kind, title in (
        ("skill", "自有技能"),
        ("plugin", "插件"),
        ("external", "外部技能收藏"),
        ("cli", "CLI 工具"),
    ):
        if kind == "external":
            external = catalog.external_skills()
            if external:
                table = _remote_table(title, len(external), "来源仓库", "简介")
                for name, entry in external.items():
                    table.add_row(
                        name, Text(str(entry["source"])), _summary_text(entry.get("description"))
                    )
                tables.append(table)
            continue

        names = catalog.names(kind)
        if not names:
            continue
        table = _remote_table(title, len(names), "最新稳定版", "简介")
        for name in names:
            latest = catalog.latest(kind, name)
            table.add_row(name, latest.version, _summary_text(latest.description))
        tables.append(table)

    presets = catalog.presets()
    if presets:
        table = _remote_table("安装预设", len(presets), "范围", "平台", "方法")
        for preset in presets.values():
            table.add_row(
                preset.name,
                preset.scope,
                ",".join(normalize_platform_ids(preset.platforms)),
                preset.method,
            )
        tables.append(table)

    console.print("远端目录", style="bold")
    if not tables:
        console.print("暂无远端条目", style="dim")
    for table in tables:
        console.print()
        console.print(table)


def _remote_table(title: str, count: int, *headers: str) -> Table:
    table = Table(
        title=f"{title}（{count}）",
        title_justify="left",
        title_style="bold cyan",
        box=box.ROUNDED,
    )
    table.add_column("名称", style="bold", overflow="fold")
    for header in headers:
        table.add_column(header, max_width=58 if header == "简介" else None, overflow="fold")
    return table


def _summary_text(value: object) -> Text:
    summary = " ".join(value.split()) if isinstance(value, str) else ""
    return Text(summary or "—")


def _status_label(healthy: bool) -> str:
    return "[green]ok[/green]" if healthy else "[red]broken[/red]"


def _latest_label(info: AssetUpdateInfo) -> str:
    if info.latest_version is None:
        return "-"
    if info.outdated:
        return f"[yellow]{info.latest_version} (可更新)[/yellow]"
    return info.latest_version


def _render_cli_update_hint(catalog: Catalog | None) -> None:
    cli_info = inspect_cli_update(catalog)
    if cli_info is not None and cli_info.outdated:
        console.print(
            f"[yellow]提示：atkits CLI 有可用更新"
            f"（{cli_info.current_version} -> {cli_info.latest_version}），"
            f"运行 atkits self-update 升级。[/yellow]"
        )


def _render_doctor_environment(home: AtkitsHome) -> None:
    config = home.load_config()
    repo = config.get("registry_repo") or "-"
    token_status = (
        "[green]已配置[/green]"
        if _token_from_env()
        else "[yellow]未配置（公开或仅离线缓存）[/yellow]"
    )
    if home.catalog_path.is_file():
        try:
            read_catalog = read_cached_catalog(home)
            catalog_status = f"[green]可用[/green]（{len(read_catalog.names('skill'))} 技能，{len(read_catalog.names('plugin'))} 插件）"
        except RegistryError as exc:
            catalog_status = f"[red]损坏[/red]（{exc}）"
    else:
        catalog_status = "[yellow]缺失（运行 atkits check 获取）[/yellow]"
    console.print(
        f"环境检查：数据目录 {_short(home.path)} · 仓库 {repo} · Token {token_status} · catalog {catalog_status}"
    )


def _render_external_installed(items: list[ExternalInstalledItem]) -> None:
    if not items:
        console.print("本机未检测到已安装的外部收藏技能。")
        return
    table = Table(title=f"本机外部收藏技能（{len(items)}）")
    table.add_column("名称")
    table.add_column("来源仓库")
    table.add_column("已检测平台", overflow="fold")
    table.add_column("路径", overflow="fold")
    for item in items:
        table.add_row(
            item.name,
            item.source or "-",
            ", ".join(item.platforms),
            "\n".join(_short(path) for path in item.paths),
        )
    console.print(table)


def _render_check_report(reports: list[StatusReport], catalog: Catalog) -> None:
    console.print("[green]已刷新远端 catalog。[/green]")
    records = [report.record for report in reports]
    if not records:
        console.print("本机暂无已安装的技能或插件。")
        _render_cli_update_hint(catalog)
        return

    outdated_groups = collect_outdated_groups(records, catalog)
    if not outdated_groups:
        console.print("所有已安装的技能与插件均为最新版本。")
        _render_cli_update_hint(catalog)
        return

    table = Table(title=f"可更新的本机安装（{len(outdated_groups)}）")
    table.add_column("类型")
    table.add_column("名称")
    table.add_column("当前版本")
    table.add_column("最新版本")
    table.add_column("范围")
    table.add_column("平台", overflow="fold")
    for group in outdated_groups:
        table.add_row(
            group.kind,
            group.name,
            ", ".join(group.current_versions),
            f"[yellow]{group.latest_version}[/yellow]",
            group.scope,
            ", ".join(group.consumers),
        )
    console.print(table)
    console.print("[dim]运行 atkits update <名称> 或 atkits update --all 更新可更新安装。[/dim]")
    _render_cli_update_hint(catalog)


def _render_install_summary(reports: list[StatusReport], catalog: Catalog | None) -> None:
    groups: dict[tuple[str, str, str | None, str, bool], list[str]] = {}
    for report in reports:
        record = report.record
        latest = _latest_label(compare_record_version(record, catalog))
        group = (record.kind, record.name, record.version, latest, report.healthy)
        groups.setdefault(group, []).extend(record.consumers)

    table = Table(title="本机安装汇总")
    table.add_column("类型")
    table.add_column("名称")
    table.add_column("版本")
    table.add_column("最新")
    table.add_column("平台", overflow="fold")
    table.add_column("状态")
    for (kind, name, version, latest, healthy), platforms in groups.items():
        table.add_row(
            kind,
            name,
            version or "-",
            latest,
            ", ".join(normalize_platform_ids(platforms)),
            _status_label(healthy),
        )
    console.print(table)


def _render_local_details(reports: list[StatusReport], catalog: Catalog | None) -> None:
    table = Table(title="本机安装")
    table.add_column("类型")
    table.add_column("名称")
    table.add_column("版本")
    table.add_column("最新")
    table.add_column("路径")
    table.add_column("平台")
    table.add_column("状态")
    for report in reports:
        record = report.record
        latest = _latest_label(compare_record_version(record, catalog))
        table.add_row(
            record.kind,
            record.name,
            record.version or "-",
            latest,
            _short(record.path),
            ",".join(record.consumers),
            _status_label(report.healthy),
        )
    console.print(table)


def _render_status(reports: list[StatusReport]) -> None:
    table = Table(title="本机安装")
    table.add_column("类型")
    table.add_column("名称")
    table.add_column("版本")
    table.add_column("路径")
    table.add_column("平台")
    table.add_column("状态")
    for report in reports:
        record = report.record
        table.add_row(
            record.kind,
            record.name,
            record.version or "-",
            _short(record.path),
            ",".join(record.consumers),
            _status_label(report.healthy),
        )
    console.print(table)


if __name__ == "__main__":
    app()
