"""3.0.2 阶段 C — 更新闭环与缓存降级（P1-1 / P1-2）。

两条主线：
1. **缓存降级**：源抓取失败时保留上次成功快照并标 stale，
   UI / CLI 必须能区分「暂时不可用（旧快照）」与「确实为空」。
2. **更新闭环**：`host.update` 只从已装记录的来源更新，四道闸门
   （有记录 / 锁定来源 / 非 stale / 版本递增+签名者一致）任一不满足即拒绝，
   防止「更新」被当成新的投毒入口（加同名恶意源诱导用户点更新）。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from tgmonitor.cli._common import CliError
from tgmonitor.cli.main import build_parser
from tgmonitor.cli.plugin import run_plugin
from tgmonitor.plugins.host import PluginHost
from tgmonitor.plugins.registry import (
    Artifact,
    InstalledPlugin,
    PluginSource,
    RemotePlugin,
    SourceFetchResult,
    add_source,
    merge_fetch_results,
    read_installed,
    write_installed,
)
from tgmonitor.ui.widgets.plugin_manager_page import PluginManagerPage

PLUGIN_TOML_TMPL = 'id = "demo"\nname = "Demo"\nversion = "{version}"\ncapabilities = ["events"]\n'
PLUGIN_PY = (
    "class Demo:\n"
    "    manifest = None\n"
    "    def activate(self, ctx): pass\n"
    "    def deactivate(self): pass\n"
)


def _zip(version: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("plugin.py", PLUGIN_PY)
        zf.writestr("plugin.toml", PLUGIN_TOML_TMPL.format(version=version))
    return buf.getvalue()


def _remote(version: str, *, url: str = "https://cdn.example.com/demo.zip") -> RemotePlugin:
    payload = _zip(version)
    return RemotePlugin(
        id="demo",
        name="Demo",
        version=version,
        artifact=Artifact(url=url, sha256=hashlib.sha256(payload).hexdigest(), size=len(payload)),
    )


def _result(
    name: str,
    *,
    version: str = "1.0.0",
    signer: str | None = None,
    url: str = "https://cdn.example.com/demo.zip",
) -> SourceFetchResult:
    return SourceFetchResult(
        source=PluginSource(name, f"https://{name}.example/p"),
        plugins=(_remote(version, url=url),),
        signer_key_id=signer,
    )


def _host(tmp_path: Path) -> PluginHost:
    return PluginHost(tmp_path)


def _getter_for(url: str, payload: bytes):
    def getter(target: str, _timeout: float, _max: int) -> bytes:
        if target == url:
            return payload
        raise AssertionError(f"意外的下载 URL: {target}")

    return getter


# ---- P1-2 缓存降级：纯函数 ----


def test_merge_success_replaces_snapshot() -> None:
    """抓取成功的源用新结果替换，旧快照不残留。"""
    fresh = (_result("官方", version="2.0.0"),)
    previous = (_result("官方", version="1.0.0"),)
    merged = merge_fetch_results(fresh, previous)
    assert len(merged) == 1
    assert merged[0].plugins[0].version == "2.0.0"
    assert merged[0].error is None and not merged[0].stale


def test_merge_failed_source_keeps_stale_snapshot() -> None:
    """抓取失败 + 有旧成功快照 → 保留旧插件/身份，挂 error 并标 stale。"""
    old = _result("官方", version="1.0.0", signer="tgmon-2026-12")
    fresh = (SourceFetchResult(source=old.source, error="503 Service Unavailable"),)
    merged = merge_fetch_results(fresh, (old,))
    assert len(merged) == 1
    result = merged[0]
    assert result.stale is True
    assert result.error == "503 Service Unavailable"
    assert result.plugins[0].version == "1.0.0"  # 旧快照
    assert result.signer_key_id == "tgmon-2026-12"  # 身份随之保留
    assert result.verified is True


def test_merge_failed_source_without_snapshot_stays_empty() -> None:
    """从未成功过的源失败 → 空 plugins + error，stale=False（不伪造旧数据）。"""
    source = PluginSource("新源", "https://new.example/p")
    fresh = (SourceFetchResult(source=source, error="connection refused"),)
    merged = merge_fetch_results(fresh, ())
    assert merged[0].stale is False
    assert merged[0].plugins == ()
    assert merged[0].error == "connection refused"


def test_merge_drops_removed_source() -> None:
    """sources.json 已删除的源不因旧快照复活。"""
    fresh = (_result("官方"),)  # 只有官方源
    previous = (_result("官方"), _result("已删源"))
    merged = merge_fetch_results(fresh, previous)
    assert [r.source.name for r in merged] == ["官方"]


# ---- P1-2 host 层：fetch_remote 走合并 ----


def test_host_fetch_remote_keeps_stale_on_failure(tmp_path: Path) -> None:
    host = _host(tmp_path)
    add_source(tmp_path, "官方", "https://官方.example/p")
    ok_index = json.dumps(
        {
            "schema": 1,
            "name": "官方",
            "plugins": [
                {
                    "id": "demo",
                    "name": "Demo",
                    "version": "1.0.0",
                    "artifact": {
                        "url": "https://cdn.example.com/demo.zip",
                        "sha256": hashlib.sha256(_zip("1.0.0")).hexdigest(),
                        "size": len(_zip("1.0.0")),
                    },
                }
            ],
        }
    ).encode()

    def first_getter(url: str, _timeout: float, _max: int) -> bytes:
        return ok_index

    asyncio.run(host.fetch_remote(getter=first_getter))
    assert host.remote_results()[0].plugins[0].version == "1.0.0"

    def failing_getter(_url: str, _timeout: float, _max: int) -> bytes:
        raise OSError("network down")

    asyncio.run(host.fetch_remote(getter=failing_getter))
    result = host.remote_results()[0]
    assert result.stale is True
    assert result.error is not None
    assert result.plugins[0].version == "1.0.0"  # 旧快照仍在


# ---- P1-1 更新闭环：四道闸门 ----


def test_update_rejects_uninstalled(tmp_path: Path) -> None:
    host = _host(tmp_path)
    assert asyncio.run(host.update("demo")) is False


def test_update_rejects_no_source_record(tmp_path: Path) -> None:
    """闸门 1：已装记录但没有 source → 拒绝（老数据/手工篡改）。"""
    host = _host(tmp_path)
    write_installed(
        tmp_path,
        {"demo": InstalledPlugin(id="demo", version="1.0.0", source="")},
    )
    host._remote_results = (_result("官方"),)
    assert asyncio.run(host.update("demo")) is False


def test_update_rejects_source_url_change(tmp_path: Path) -> None:
    """闸门 2：同名源换 URL = 换源，拒绝（防诱导更新到恶意包）。"""
    host = _host(tmp_path)
    write_installed(
        tmp_path,
        {
            "demo": InstalledPlugin(
                id="demo",
                version="1.0.0",
                source="官方",
                source_url="https://official.example/p",
            )
        },
    )
    host._remote_results = (_result("官方", version="2.0.0"),)
    assert asyncio.run(host.update("demo")) is False


def test_update_rejects_stale_snapshot(tmp_path: Path) -> None:
    """闸门 3：源本次抓取失败（旧快照）不得用于更新。"""
    host = _host(tmp_path)
    write_installed(
        tmp_path,
        {
            "demo": InstalledPlugin(
                id="demo", version="1.0.0", source="官方", source_url="https://官方.example/p"
            )
        },
    )
    stale = _result("官方", version="2.0.0")
    host._remote_results = (
        SourceFetchResult(source=stale.source, plugins=stale.plugins, error="503", stale=True),
    )
    assert asyncio.run(host.update("demo")) is False


def test_update_rejects_same_or_older_version(tmp_path: Path) -> None:
    """闸门 4a：远端版本不更新 → 拒绝，已装记录不变。"""
    host = _host(tmp_path)
    write_installed(
        tmp_path,
        {
            "demo": InstalledPlugin(
                id="demo", version="2.0.0", source="官方", source_url="https://官方.example/p"
            )
        },
    )
    host._remote_results = (_result("官方", version="1.0.0"),)
    assert asyncio.run(host.update("demo")) is False
    assert read_installed(tmp_path)["demo"].version == "2.0.0"


def test_update_rejects_signer_change(tmp_path: Path) -> None:
    """闸门 4b：已验签插件的新索引换成另一个 key → 拒绝（防降级/换签名者）。"""
    host = _host(tmp_path)
    write_installed(
        tmp_path,
        {
            "demo": InstalledPlugin(
                id="demo",
                version="1.0.0",
                source="官方",
                source_url="https://官方.example/p",
                signer_key_id="tgmon-2026-12",
            )
        },
    )
    host._remote_results = (_result("官方", version="2.0.0", signer="attacker-key"),)
    assert asyncio.run(host.update("demo")) is False


def test_update_rejects_signed_to_unsigned(tmp_path: Path) -> None:
    """闸门 4b：已验签插件更新成未签名索引 → 拒绝（降级攻击）。"""
    host = _host(tmp_path)
    write_installed(
        tmp_path,
        {
            "demo": InstalledPlugin(
                id="demo",
                version="1.0.0",
                source="官方",
                source_url="https://官方.example/p",
                signer_key_id="tgmon-2026-12",
            )
        },
    )
    host._remote_results = (_result("官方", version="2.0.0", signer=None),)
    assert asyncio.run(host.update("demo")) is False


def test_update_happy_path(tmp_path: Path) -> None:
    """完整更新：锁定原来源 → 下载校验 → 原子替换 → 记录新版本与身份。"""
    host = _host(tmp_path)
    url = "https://cdn.example.com/v2.zip"
    write_installed(
        tmp_path,
        {
            "demo": InstalledPlugin(
                id="demo",
                version="1.0.0",
                source="官方",
                source_url="https://官方.example/p",
                signer_key_id="tgmon-2026-12",
            )
        },
    )
    host._remote_results = (_result("官方", version="2.0.0", signer="tgmon-2026-12", url=url),)
    payload = _zip("2.0.0")
    assert asyncio.run(host.update("demo", getter=_getter_for(url, payload))) is True
    rec = read_installed(tmp_path)["demo"]
    assert rec.version == "2.0.0"
    assert rec.signer_key_id == "tgmon-2026-12"
    assert rec.source == "官方"


def test_update_ignores_malicious_same_id_source(tmp_path: Path) -> None:
    """投毒场景：多源同 id，恶意源有更高版本 —— 更新只认已装来源，绝不切源。"""
    host = _host(tmp_path)
    write_installed(
        tmp_path,
        {
            "demo": InstalledPlugin(
                id="demo",
                version="1.0.0",
                source="官方",
                source_url="https://官方.example/p",
                signer_key_id="tgmon-2026-12",
            )
        },
    )
    url = "https://cdn.example.com/v2.zip"
    host._remote_results = (
        _result("恶意源", version="9.9.9", signer="attacker-key"),
        _result("官方", version="2.0.0", signer="tgmon-2026-12", url=url),
    )
    payload = _zip("2.0.0")
    assert asyncio.run(host.update("demo", getter=_getter_for(url, payload))) is True
    assert read_installed(tmp_path)["demo"].version == "2.0.0"
    assert read_installed(tmp_path)["demo"].source == "官方"


# ---- CLI / UI ----


def test_cli_update_registered_and_runs(tmp_path: Path) -> None:
    """CLI update 解析、路由、未安装时给出明确错误。"""
    parser = build_parser()
    args = parser.parse_args(["plugin", "update", "demo", "--yes"])
    assert args.cmd == "plugin" and args.plugin_cmd == "update"
    host = _host(tmp_path)
    with pytest.raises(CliError, match="未安装"):
        asyncio.run(run_plugin(args, host=host))


def test_cli_update_requires_yes(tmp_path: Path) -> None:
    args = build_parser().parse_args(["plugin", "update", "demo"])
    host = _host(tmp_path)
    with pytest.raises(CliError, match="--yes"):
        asyncio.run(run_plugin(args, host=host))


def test_cli_update_end_to_end_without_prefetched_cache(tmp_path: Path) -> None:
    """真实 CLI 单次命令路径：不预注入缓存，靠 getter 现场抓 index + zip。"""
    host = _host(tmp_path)
    add_source(tmp_path, "官方", "https://official.example/p")
    write_installed(
        tmp_path,
        {
            "demo": InstalledPlugin(
                id="demo",
                version="1.0.0",
                source="官方",
                source_url="https://official.example/p",
            )
        },
    )
    artifact_url = "https://cdn.example.com/v2.zip"
    payload = _zip("2.0.0")
    index = json.dumps(
        {
            "schema": 1,
            "name": "官方",
            "plugins": [
                {
                    "id": "demo",
                    "name": "Demo",
                    "version": "2.0.0",
                    "artifact": {
                        "url": artifact_url,
                        "sha256": hashlib.sha256(payload).hexdigest(),
                        "size": len(payload),
                    },
                }
            ],
        }
    ).encode()

    def getter(url: str, _timeout: float, _max: int) -> bytes:
        if url.endswith("/index.json"):
            return index
        if url == artifact_url:
            return payload
        raise AssertionError(f"意外的 URL: {url}")

    args = build_parser().parse_args(["plugin", "update", "demo", "--yes", "--json"])
    assert asyncio.run(run_plugin(args, host=host, getter=getter)) == 0
    assert read_installed(tmp_path)["demo"].version == "2.0.0"


def test_ui_update_button_and_stale_hint(qapp, qloop, tmp_path: Path, monkeypatch) -> None:
    """UI：可更新行启用更新按钮；stale 源显示「暂时不可用」提示。"""
    monkeypatch.setattr("tgmonitor.plugins.loader.discover_entry_points", lambda: [])
    host = _host(tmp_path)
    stale = _result("官方", version="2.0.0", signer="tgmon-2026-12")
    host._remote_results = (
        SourceFetchResult(source=stale.source, plugins=stale.plugins, error="503", stale=True),
    )
    write_installed(
        tmp_path,
        {
            "demo": InstalledPlugin(
                id="demo", version="1.0.0", source="官方", source_url="https://官方.example/p"
            )
        },
    )
    page = PluginManagerPage(host, qloop)
    assert page.remote_table.rowCount() == 1
    assert "暂时不可用" in page.lbl_source_status.text()
    page.remote_table.selectRow(0)
    assert page.btn_update.isEnabled() is True
    assert page.btn_update.objectName() == "pluginRemoteUpdateBtn"
    page.cleanup()
