"""CLI `plugin` 子命令 — 插件管理（3.0.1）。

与 GUI 设置页第 8 页签共用同一套 `PluginHost` API，不做第二套实现：
    list                 列出已发现插件（状态 / 版本 / 来源）
    sources              列出已添加的源
    source-add <name> <url>     添加 HTTPS 源
    source-remove <name>        删除源
    refresh              从所有源抓取最新索引（--json 输出远端目录）
    remote               列出缓存的远端可安装插件（--json）
    install <id> [--source name] [--yes]
    update <id> --yes
    uninstall <id> --yes
    enable <id> / disable <id>
    config-get <id> [key] / config-set <id> <key> <value> --yes

架构铁律：本模块绝不 import PySide6 / qasync / ui。`plugins/` 与 `cli/`
都是零 GUI 依赖层，host 的网络下载走 asyncio.to_thread，CLI 裸 asyncio.run
即可，不阻塞任何事件循环。

CLI 不需要 Telegram 登录即可管理插件：用 `cli_context(skip_ready=True)`，
只装配后端以拿到 `PLUGIN_HOST`（bootstrap 内已激活），不强制 ready 检查。
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Awaitable, Callable
from typing import Any

from tgmonitor.plugins.config import parse_config_value
from tgmonitor.plugins.host import PLUGIN_HOST, PluginHost, PluginState
from tgmonitor.plugins.registry import InstalledPlugin, is_https_url, update_available

_STATE_LABELS: dict[str, str] = {
    PluginState.ACTIVE.value: "已启用",
    PluginState.DISABLED.value: "已停用",
    PluginState.FAILED.value: "失败",
    PluginState.DISCOVERED.value: "已发现",
}

Handler = Callable[[argparse.Namespace, PluginHost, Any], Awaitable[None]]


def _emit(data: Any, *, as_json: bool, text_rows: list[str]) -> None:
    from tgmonitor.cli._common import emit

    emit(data, as_json=as_json, text_rows=text_rows)


def _require_yes(args: argparse.Namespace, action: str) -> None:
    from tgmonitor.cli._common import CliError

    if not getattr(args, "yes", False):
        raise CliError(f"{action} 会修改本地插件状态,请加 --yes 确认")


def _json_flag(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False))


def _remote_rows(host: PluginHost) -> list[dict[str, Any]]:
    installed = host.installed_versions()
    conflicts = host.source_conflicts()
    rows: list[dict[str, Any]] = []
    for result in host.remote_results():
        for plugin in result.plugins:
            row: dict[str, Any] = {
                "id": plugin.id,
                "name": plugin.name,
                "version": plugin.version,
                "source": result.source.name,
                "description": plugin.description,
                "installed_version": installed.get(plugin.id),
                # 身份分两层：publisher 是索引声明（可伪造），signer_key_id 是
                # 验签通过后的密码学证明，不可混为一谈。
                "publisher": plugin.publisher,
                "signer_key_id": result.signer_key_id,
                "verified": result.verified,
                "source_url": result.source.url,
                "conflict_sources": conflicts.get(plugin.id, ()),
            }
            if plugin.id in installed:
                row["update_available"] = update_available(
                    InstalledPlugin(id=plugin.id, version=installed[plugin.id], source=""),
                    plugin,
                )
            rows.append(row)
        if result.error:
            rows.append({"source": result.source.name, "error": result.error})
    return rows


# ---- 只读查询 ----


async def _show_list(args: argparse.Namespace, host: PluginHost, _getter: Any) -> None:
    rows = [
        {
            "id": pid,
            "name": rec.manifest.name,
            "version": rec.manifest.version,
            "state": rec.state.value,
            "source": rec.source,
            "error": rec.error,
        }
        for pid, rec in sorted(host.records().items())
    ]
    _emit(
        rows,
        as_json=_json_flag(args),
        text_rows=[
            "\t".join(
                (
                    str(r["id"]),
                    str(r["name"]),
                    str(r["version"]),
                    _STATE_LABELS.get(str(r["state"]), str(r["state"])),
                    str(r["source"]),
                )
            )
            for r in rows
        ],
    )


async def _show_sources(args: argparse.Namespace, host: PluginHost, _getter: Any) -> None:
    rows = [{"name": name, "url": url} for name, url in host.sources()]
    _emit(
        rows,
        as_json=_json_flag(args),
        text_rows=[f"{r['name']}\t{r['url']}" for r in rows],
    )


async def _show_remote(args: argparse.Namespace, host: PluginHost, _getter: Any) -> None:
    rows = _remote_rows(host)
    _emit(
        rows,
        as_json=_json_flag(args),
        text_rows=[
            f"{r['id']}\t{r['name']}\t{r['version']}\t{r['source']}"
            + f"\t{r.get('publisher') or '-'}"
            + (f"\t已验证:{r['signer_key_id']}" if r.get("verified") else "\t未验证")
            + ("\t同名冲突" if r.get("conflict_sources") else "")
            + ("\t可更新" if r.get("update_available") else "")
            + (f"\t错误: {r['error']}" if r.get("error") else "")
            for r in rows
        ],
    )


async def _show_config(args: argparse.Namespace, host: PluginHost, _getter: Any) -> None:
    config = host.config_for(args.plugin_id)
    key = getattr(args, "key", None)
    if key:
        if key not in config:
            from tgmonitor.cli._common import CliError

            raise CliError(f"配置键不存在: {key}")
        data: Any = {key: config[key]}
        rows = [f"{key} = {json.dumps(config[key], ensure_ascii=False)}"]
    else:
        data = config
        rows = [f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in sorted(config.items())]
    _emit(data, as_json=_json_flag(args), text_rows=rows)


# ---- 写操作 ----


async def _add_source(args: argparse.Namespace, host: PluginHost, _getter: Any) -> None:
    from tgmonitor.cli._common import CliError

    _require_yes(args, "source add")
    if not is_https_url(args.url):
        raise CliError("源 URL 必须是合法的 HTTPS 地址")
    try:
        host.add_source(args.name, args.url)
    except ValueError as exc:
        raise CliError(str(exc)) from exc
    _emit(
        {"ok": True, "name": args.name, "url": args.url},
        as_json=_json_flag(args),
        text_rows=[f"已添加源 {args.name}"],
    )


async def _remove_source(args: argparse.Namespace, host: PluginHost, _getter: Any) -> None:
    from tgmonitor.cli._common import CliError

    _require_yes(args, "source remove")
    if args.name not in dict(host.sources()):
        raise CliError(f"源不存在: {args.name}")
    host.remove_source(args.name)
    _emit(
        {"ok": True, "name": args.name},
        as_json=_json_flag(args),
        text_rows=[f"已删除源 {args.name}"],
    )


async def _refresh(args: argparse.Namespace, host: PluginHost, getter: Any) -> None:
    from tgmonitor.cli._common import CliError

    results = await host.fetch_remote(getter=getter)
    rows = _remote_rows(host)
    errors = [r for r in rows if r.get("error")]
    _emit(
        {
            "sources": len(results),
            "plugins": [r for r in rows if not r.get("error")],
            "errors": errors,
        },
        as_json=_json_flag(args),
        text_rows=[f"已抓取 {len(results)} 个源, {len(rows)} 条结果"]
        + [f"错误: {e['source']}: {e['error']}" for e in errors],
    )
    if errors and not _json_flag(args):
        raise CliError("部分源抓取失败,详见上方输出")


async def _install(args: argparse.Namespace, host: PluginHost, getter: Any) -> None:
    from tgmonitor.cli._common import CliError

    _require_yes(args, "install")
    source_name = getattr(args, "source", None)
    if source_name is None:
        conflicts = host.source_conflicts()
        if args.plugin_id in conflicts:
            raise CliError(
                f"插件 {args.plugin_id} 被多个源声明: {', '.join(conflicts[args.plugin_id])}；"
                "必须显式指定来源，例如 --source <源名>"
            )
    ok = await host.install(args.plugin_id, source_name=source_name, getter=getter)
    if not ok:
        raise CliError("安装失败: 插件不在源中 / 校验未通过,详见日志")
    _emit(
        {"ok": True, "id": args.plugin_id, "enabled": False},
        as_json=_json_flag(args),
        text_rows=[f"已安装 {args.plugin_id}(默认未启用,请 plugin enable --yes)"],
    )


async def _update(args: argparse.Namespace, host: PluginHost, getter: Any) -> None:
    from tgmonitor.cli._common import CliError

    _require_yes(args, "update")
    pid = args.plugin_id
    if pid not in host.installed_versions():
        raise CliError(f"插件未安装,无法更新: {pid}")
    ok = await host.update(pid, getter=getter)
    if not ok:
        raise CliError("更新失败: 已是最新 / 来源不可用 / 签名者变更 / 校验失败,详见日志")
    _emit(
        {"ok": True, "id": pid, "version": host.installed_versions().get(pid, "")},
        as_json=_json_flag(args),
        text_rows=[f"已更新 {pid}(代码变更需重启应用后生效)"],
    )


async def _uninstall(args: argparse.Namespace, host: PluginHost, _getter: Any) -> None:
    from tgmonitor.cli._common import CliError

    _require_yes(args, "uninstall")
    if not host.uninstall(args.plugin_id):
        raise CliError(f"卸载失败: 插件目录不存在: {args.plugin_id}")
    _emit(
        {"ok": True, "id": args.plugin_id},
        as_json=_json_flag(args),
        text_rows=[f"已卸载 {args.plugin_id}"],
    )


async def _toggle(args: argparse.Namespace, host: PluginHost, _getter: Any) -> None:
    from tgmonitor.cli._common import CliError

    action = str(getattr(args, "plugin_cmd", ""))
    _require_yes(args, action)
    if args.plugin_id not in host.records():
        raise CliError(f"插件未发现: {args.plugin_id}")
    ok = host.enable(args.plugin_id) if action == "enable" else host.disable(args.plugin_id)
    if not ok:
        raise CliError(f"{action} 失败,详见日志")
    _emit(
        {"ok": True, "id": args.plugin_id, "state": action + "d"},
        as_json=_json_flag(args),
        text_rows=[f"已{action} {args.plugin_id}(即时生效)"],
    )


async def _set_config(args: argparse.Namespace, host: PluginHost, _getter: Any) -> None:
    from tgmonitor.cli._common import CliError

    _require_yes(args, "config set")
    config = host.config_for(args.plugin_id)
    config[args.key] = parse_config_value(args.value)
    try:
        host.save_config(args.plugin_id, config)
    except (OSError, TypeError, ValueError) as exc:
        raise CliError(f"配置写盘失败: {exc}") from exc
    _emit(
        {"ok": True, "id": args.plugin_id, "key": args.key, "value": config[args.key]},
        as_json=_json_flag(args),
        text_rows=[f"已设置 {args.plugin_id}.{args.key}"],
    )


_HANDLERS: dict[str, Handler] = {
    "list": _show_list,
    "sources": _show_sources,
    "remote": _show_remote,
    "config-get": _show_config,
    "source-add": _add_source,
    "source-remove": _remove_source,
    "refresh": _refresh,
    "install": _install,
    "update": _update,
    "uninstall": _uninstall,
    "enable": _toggle,
    "disable": _toggle,
    "config-set": _set_config,
}


async def run_plugin(
    args: argparse.Namespace,
    *,
    host: PluginHost | None = None,
    getter: Any = None,
) -> int:
    """路由 plugin 子动作。host 注入用于测试（跳过 bootstrap）。"""
    from tgmonitor.cli._common import CliError, cli_context

    cmd = str(getattr(args, "plugin_cmd", ""))
    handler = _HANDLERS.get(cmd)
    if handler is None:
        raise CliError(
            "用法: tgmon-cli plugin {list|sources|source-add|source-remove|refresh|remote|"
            "install|update|uninstall|enable|disable|config-get|config-set} ..."
        )

    if host is not None:
        await handler(args, host, getter)
        return 0
    async with cli_context(args, skip_ready=True) as (_app, _mon, _settings):
        await handler(args, PLUGIN_HOST, getter)
        return 0
