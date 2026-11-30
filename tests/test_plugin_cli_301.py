"""3.0.1 CLI `plugin` 子命令契约 — 注册表同步 / 源管理 / 安装 / 启停 / 配置。

手法：直接调 `run_plugin(args, host=PluginHost(tmp_path))`，注入临时 host 跳过
bootstrap；网络走 getter 注入。同时验证 CLI_SUBCOMMANDS / _DISPATCH / parser
三处单一真源同步（test_cli.py 的精确集合断言继续守护内置表面）。
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from tgmonitor.cli.main import _DISPATCH, CLI_SUBCOMMANDS, build_parser
from tgmonitor.cli.plugin import run_plugin
from tgmonitor.core.config import Settings
from tgmonitor.core.events import EventBus
from tgmonitor.plugins.host import PluginHost, PluginState
from tgmonitor.plugins.registry import add_source

PLUGIN_TOML = 'id = "demo"\nname = "Demo"\nversion = "1.0.0"\ncapabilities = ["events"]\n'
PLUGIN_PY = (
    "class Demo:\n"
    "    manifest = None\n"
    "    def activate(self, ctx): pass\n"
    "    def deactivate(self): pass\n"
)


def _zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("plugin.py", PLUGIN_PY)
        zf.writestr("plugin.toml", PLUGIN_TOML)
    return buf.getvalue()


def _index(payload: bytes) -> bytes:
    return json.dumps(
        {
            "schema": 1,
            "name": "测试源",
            "plugins": [
                {
                    "id": "demo",
                    "name": "Demo",
                    "version": "1.0.0",
                    "artifact": {
                        "url": "https://cdn.example.com/demo.zip",
                        "sha256": hashlib.sha256(payload).hexdigest(),
                        "size": len(payload),
                    },
                }
            ],
        }
    ).encode()


def _getter(payload: bytes):
    def get(url: str, timeout: float, max_bytes: int) -> bytes:
        return _index(payload) if url.endswith("index.json") else payload

    return get


def _host(tmp_path: Path, *, enabled: frozenset[str] = frozenset()) -> PluginHost:
    from unittest.mock import AsyncMock

    host = PluginHost(tmp_path / "plugins")
    host.activate_all(
        EventBus(),
        app_services={"messages": AsyncMock(), "media": AsyncMock(), "channels": AsyncMock()},
        settings=Settings.for_test(),
    )
    return host


def test_plugin_command_registered_everywhere() -> None:
    assert "plugin" in CLI_SUBCOMMANDS
    assert set(_DISPATCH) | {"help"} == CLI_SUBCOMMANDS
    parser = build_parser()
    args = parser.parse_args(["plugin", "list"])
    assert args.cmd == "plugin" and args.plugin_cmd == "list"


def test_plugin_parser_subcommands_all_parse() -> None:
    parser = build_parser()
    cases = [
        ["plugin", "sources", "--json"],
        ["plugin", "source-add", "官方", "https://x.example/p", "--yes"],
        ["plugin", "source-remove", "官方", "--yes"],
        ["plugin", "refresh"],
        ["plugin", "remote", "--json"],
        ["plugin", "install", "demo", "--source", "官方", "--yes"],
        ["plugin", "uninstall", "demo", "--yes"],
        ["plugin", "enable", "demo", "--yes"],
        ["plugin", "disable", "demo", "--yes"],
        ["plugin", "config-get", "demo", "key"],
        ["plugin", "config-set", "demo", "key", "42", "--yes"],
    ]
    for argv in cases:
        args = parser.parse_args(argv)
        assert args.cmd == "plugin" and args.plugin_cmd is not None, argv


def test_source_add_and_remove(tmp_path: Path, capsys) -> None:
    host = _host(tmp_path)
    args = build_parser().parse_args(
        ["plugin", "source-add", "官方", "https://x.example/p", "--yes"]
    )
    assert __import__("asyncio").run(run_plugin(args, host=host)) == 0
    assert ("官方", "https://x.example/p") in host.sources()
    args = build_parser().parse_args(["plugin", "source-remove", "官方", "--yes"])
    assert __import__("asyncio").run(run_plugin(args, host=host)) == 0
    assert host.sources() == ()


def test_source_add_requires_yes_and_https(tmp_path: Path) -> None:
    from tgmonitor.cli._common import CliError

    host = _host(tmp_path)
    args = build_parser().parse_args(["plugin", "source-add", "x", "https://x.example/p"])
    with pytest.raises(CliError, match="--yes"):
        __import__("asyncio").run(run_plugin(args, host=host))
    args = build_parser().parse_args(["plugin", "source-add", "x", "http://x.example/p", "--yes"])
    with pytest.raises(CliError, match="HTTPS"):
        __import__("asyncio").run(run_plugin(args, host=host))


def test_refresh_remote_install_enable_disable(tmp_path: Path) -> None:
    import asyncio

    host = _host(tmp_path)
    add_source(host.plugins_dir, "测试源", "https://x.example/p")
    payload = _zip()
    getter = _getter(payload)

    args = build_parser().parse_args(["plugin", "refresh"])
    assert asyncio.run(run_plugin(args, host=host, getter=getter)) == 0
    assert len(host.remote_results()[0].plugins) == 1

    args = build_parser().parse_args(["plugin", "remote", "--json"])
    assert asyncio.run(run_plugin(args, host=host, getter=getter)) == 0

    args = build_parser().parse_args(["plugin", "install", "demo", "--yes"])
    assert asyncio.run(run_plugin(args, host=host, getter=getter)) == 0
    assert "demo" in host.records()
    assert host.records()["demo"].state is PluginState.DISABLED

    args = build_parser().parse_args(["plugin", "enable", "demo", "--yes"])
    assert asyncio.run(run_plugin(args, host=host, getter=getter)) == 0
    assert host.records()["demo"].state is PluginState.ACTIVE

    args = build_parser().parse_args(["plugin", "disable", "demo", "--yes"])
    assert asyncio.run(run_plugin(args, host=host, getter=getter)) == 0
    assert host.records()["demo"].state is PluginState.DISABLED

    args = build_parser().parse_args(["plugin", "list"])
    assert asyncio.run(run_plugin(args, host=host, getter=getter)) == 0

    args = build_parser().parse_args(["plugin", "uninstall", "demo", "--yes"])
    assert asyncio.run(run_plugin(args, host=host, getter=getter)) == 0
    assert not (host.plugins_dir / "demo").exists()


def test_config_get_set_preserves_types(tmp_path: Path) -> None:
    import asyncio

    host = _host(tmp_path)
    args = build_parser().parse_args(["plugin", "config-set", "demo", "count", "42", "--yes"])
    assert asyncio.run(run_plugin(args, host=host)) == 0
    assert host.config_for("demo") == {"count": 42}
    args = build_parser().parse_args(["plugin", "config-set", "demo", "name", "hello", "--yes"])
    assert asyncio.run(run_plugin(args, host=host)) == 0
    assert host.config_for("demo") == {"count": 42, "name": "hello"}
    args = build_parser().parse_args(["plugin", "config-get", "demo", "count"])
    assert asyncio.run(run_plugin(args, host=host)) == 0


def test_cli_module_has_no_qt_import() -> None:
    """守护：cli/ 下不得出现 PySide6 / qasync import（AST 静态扫描）。"""
    import ast

    src = (Path(__import__("tgmonitor").__file__).parent / "cli" / "plugin.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith(("PySide6", "qasync")) for a in node.names)
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(("PySide6", "qasync", "tgmonitor.ui"))
