"""3.0.1 插件源协议契约 — index.json 解析 / 安全下载 / zip 安装 / 回滚。

手法:所有网络读取走注入的假 getter(签名 `(url, timeout, max_bytes) -> bytes`),
不触真实网络;zip 用 `zipfile` 在内存构造,覆盖合法包与全部越界攻击面。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import urllib.request
import zipfile
from pathlib import Path

import pytest

from tgmonitor.plugins.host import PLUGIN_HOST, PluginHost
from tgmonitor.plugins.manifest import parse_version
from tgmonitor.plugins.registry import (
    MAX_TOTAL_UNCOMPRESSED,
    USER_AGENT,
    Artifact,
    InstallError,
    PluginIndex,
    PluginSource,
    RegistryFetchError,
    RegistryValidationError,
    SourceFetchResult,
    add_source,
    fetch_all_sources,
    find_remote,
    http_get,
    index_to_dict,
    install_plugin,
    is_https_url,
    read_installed,
    read_sources,
    remove_source,
    uninstall_plugin,
    update_available,
)

PLUGIN_TOML = 'id = "demo"\nname = "Demo"\nversion = "1.2.0"\ncapabilities = ["events"]\n'
PLUGIN_PY = (
    "class Demo:\n"
    "    manifest = None\n"
    "    def activate(self, ctx): pass\n"
    "    def deactivate(self): pass\n"
)


def _make_zip(files: dict[str, str | bytes], *, symlink: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
        if symlink is not None:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = 0o120777 << 16
            zf.writestr(info, "../outside")
    return buf.getvalue()


def _remote(data: bytes | None = None, *, pid: str = "demo", version: str = "1.2.0"):
    from tgmonitor.plugins.registry import RemotePlugin

    payload = (
        data
        if data is not None
        else _make_zip({"plugin.py": PLUGIN_PY, "plugin.toml": PLUGIN_TOML})
    )
    return RemotePlugin(
        id=pid,
        name="Demo",
        version=version,
        artifact=Artifact(
            url="https://cdn.example.com/demo.zip",
            sha256=hashlib.sha256(payload).hexdigest(),
            size=len(payload),
        ),
    )


def _index_bytes(plugins: list[dict]) -> bytes:
    return json.dumps({"schema": 1, "name": "官方源", "plugins": plugins}).encode()


# ---- URL 与索引 ----


def test_is_https_url_rejects_plaintext_and_relative() -> None:
    assert is_https_url("https://example.com/plugins")
    assert not is_https_url("http://example.com/plugins")
    assert not is_https_url("ftp://example.com/x")
    assert not is_https_url("/local/path")
    assert not is_https_url("https://")


def test_index_url_appends_index_json() -> None:
    assert (
        PluginSource("a", "https://example.com/plugins").index_url
        == "https://example.com/plugins/index.json"
    )
    assert PluginSource("b", "https://example.com/plugins/").index_url.endswith(
        "/plugins/index.json"
    )


def test_http_get_rejects_non_https_without_network() -> None:
    with pytest.raises(RegistryFetchError):
        http_get("http://example.com/index.json", 1, 100)


def test_http_get_sends_product_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """守护:裸 urllib 的 UA 会被 CDN 403(实测官方源),必须带产品 UA。"""
    seen: dict[str, str] = {}

    class _Response:
        def __enter__(self) -> _Response:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def geturl(self) -> str:
            return "https://example.com/index.json"

        def read(self, _n: int) -> bytes:
            return b"{}"

    def fake_urlopen(req: urllib.request.Request, *, timeout: float) -> _Response:
        seen["ua"] = req.get_header("User-agent") or ""
        return _Response()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert http_get("https://example.com/index.json", 1, 100) == b"{}"
    assert seen["ua"] == USER_AGENT


def test_parse_index_happy_path() -> None:
    remote = _remote()
    raw = _index_bytes(
        [
            {
                "id": remote.id,
                "name": remote.name,
                "version": remote.version,
                "artifact": remote.artifact.to_dict()
                if hasattr(remote.artifact, "to_dict")
                else {
                    "url": remote.artifact.url,
                    "sha256": remote.artifact.sha256,
                    "size": remote.artifact.size,
                },
            }
        ]
    )
    idx = PluginIndex.from_bytes(raw)
    assert idx.name == "官方源"
    assert len(idx.plugins) == 1
    assert idx.plugins[0].artifact.sha256 == remote.artifact.sha256


def test_parse_index_rejects_bad_schema_and_duplicate_ids() -> None:
    with pytest.raises(RegistryValidationError, match="schema"):
        PluginIndex.from_bytes(b'{"schema": 99, "plugins": []}')
    entry = {
        "id": "dup",
        "artifact": {"url": "https://x.example/a.zip", "sha256": "0" * 64},
    }
    with pytest.raises(RegistryValidationError, match="重复"):
        PluginIndex.from_bytes(_index_bytes([entry, entry]))


def test_parse_index_rejects_plaintext_artifact_and_short_hash() -> None:
    with pytest.raises(RegistryValidationError, match="HTTPS"):
        PluginIndex.from_bytes(
            _index_bytes(
                [
                    {
                        "id": "a",
                        "artifact": {"url": "http://x/a.zip", "sha256": "0" * 64},
                    }
                ]
            )
        )
    with pytest.raises(RegistryValidationError, match="sha256"):
        PluginIndex.from_bytes(
            _index_bytes(
                [
                    {
                        "id": "a",
                        "artifact": {"url": "https://x/a.zip", "sha256": "abc"},
                    }
                ]
            )
        )


def test_parse_index_rejects_unsafe_id() -> None:
    with pytest.raises(RegistryValidationError, match="id"):
        PluginIndex.from_bytes(
            _index_bytes(
                [
                    {
                        "id": "../evil",
                        "artifact": {"url": "https://x/a.zip", "sha256": "0" * 64},
                    }
                ]
            )
        )


def test_index_to_dict_is_json_ready() -> None:
    idx = PluginIndex.from_bytes(_index_bytes([]))
    assert index_to_dict(idx)["schema"] == 1
    assert index_to_dict(idx)["plugins"] == []


# ---- sources.json ----


def test_sources_add_remove_and_validate(tmp_path: Path) -> None:
    sources = add_source(tmp_path, "官方", "https://example.com/p")
    assert len(sources) == 1
    # 同名 / 同 URL 幂等
    assert add_source(tmp_path, "官方", "https://example.com/other") == sources
    assert add_source(tmp_path, "另一个", "https://example.com/p") == sources
    with pytest.raises(RegistryValidationError):
        add_source(tmp_path, "bad", "http://example.com/p")
    sources = remove_source(tmp_path, "官方")
    assert sources == ()


def test_read_sources_skips_corrupt_entries(tmp_path: Path) -> None:
    (tmp_path / "sources.json").write_text(
        json.dumps(
            {
                "sources": [
                    {"name": "ok", "url": "https://x.example/p"},
                    {"name": "bad", "url": "http://x.example/p"},
                    "not a dict",
                ]
            }
        ),
        encoding="utf-8",
    )
    assert [s.name for s in read_sources(tmp_path)] == ["ok"]


# ---- 安装安全 ----


def _getter_for(payload: bytes):
    def getter(url: str, timeout: float, max_bytes: int) -> bytes:
        assert url.startswith("https://")
        assert max_bytes > len(payload)
        return payload

    return getter


def test_install_flat_package_and_record(tmp_path: Path) -> None:
    remote = _remote()
    dest = asyncio.run(
        install_plugin(
            tmp_path,
            remote,
            "官方",
            getter=_getter_for(
                remote and _make_zip({"plugin.py": PLUGIN_PY, "plugin.toml": PLUGIN_TOML})
            ),
        )
    )
    assert (dest / "plugin.py").exists()
    assert read_installed(tmp_path)["demo"].version == "1.2.0"
    assert read_installed(tmp_path)["demo"].source == "官方"
    assert list(tmp_path.glob(".install-*")) == []


def test_install_wrapped_package(tmp_path: Path) -> None:
    payload = _make_zip({"demo/plugin.py": PLUGIN_PY, "demo/plugin.toml": PLUGIN_TOML})
    remote = _remote(payload)
    dest = asyncio.run(install_plugin(tmp_path, remote, "源", getter=_getter_for(payload)))
    assert (dest / "plugin.toml").exists()


def test_install_rejects_sha256_mismatch(tmp_path: Path) -> None:
    remote = _remote()
    wrong = _make_zip({"plugin.py": "x", "plugin.toml": PLUGIN_TOML})
    with pytest.raises(RegistryValidationError, match="SHA256"):
        asyncio.run(install_plugin(tmp_path, remote, "源", getter=_getter_for(wrong)))
    assert list(tmp_path.iterdir()) == [] or all(
        p.name in ("sources.json", "installed.json") for p in tmp_path.iterdir()
    )


def test_install_rejects_zip_slip(tmp_path: Path) -> None:
    payload = _make_zip(
        {
            "../evil.py": "pwned",
            "plugin.py": PLUGIN_PY,
            "plugin.toml": PLUGIN_TOML,
        }
    )
    remote = _remote(payload)
    with pytest.raises(RegistryValidationError, match="越界|非法"):
        asyncio.run(install_plugin(tmp_path, remote, "源", getter=_getter_for(payload)))


def test_install_rejects_symlink(tmp_path: Path) -> None:
    payload = _make_zip(
        {"plugin.py": PLUGIN_PY, "plugin.toml": PLUGIN_TOML},
        symlink="link",
    )
    remote = _remote(payload)
    with pytest.raises(RegistryValidationError, match="符号链接"):
        asyncio.run(install_plugin(tmp_path, remote, "源", getter=_getter_for(payload)))


def test_install_rejects_id_mismatch(tmp_path: Path) -> None:
    payload = _make_zip(
        {
            "plugin.py": PLUGIN_PY,
            "plugin.toml": PLUGIN_TOML.replace('id = "demo"', 'id = "other"'),
        }
    )
    remote = _remote(payload)
    with pytest.raises(RegistryValidationError, match="不符"):
        asyncio.run(install_plugin(tmp_path, remote, "源", getter=_getter_for(payload)))


def test_install_rolls_back_existing_version(tmp_path: Path) -> None:
    old = tmp_path / "demo"
    old.mkdir()
    (old / "plugin.toml").write_text('id = "demo"\nversion = "1.0.0"\n')
    (old / "marker.txt").write_text("old")
    payload = _make_zip({"plugin.py": PLUGIN_PY, "plugin.toml": PLUGIN_TOML})
    remote = _remote(payload)
    asyncio.run(install_plugin(tmp_path, remote, "源", getter=_getter_for(payload)))
    assert not (tmp_path / "marker.txt").exists()  # 旧目录已替换
    assert (tmp_path / "demo/plugin.toml").exists()
    assert list(tmp_path.glob(".backup-*")) == []


def test_install_rejects_too_new_min_app_version(tmp_path: Path) -> None:
    remote = _remote()
    from dataclasses import replace

    remote = replace(remote, min_app_version="99.0.0")
    with pytest.raises(RegistryValidationError, match="宿主"):
        asyncio.run(
            install_plugin(tmp_path, remote, "源", api_version="3.0.1", getter=_getter_for(b""))
        )


def test_uninstall_removes_dir_and_record(tmp_path: Path) -> None:
    payload = _make_zip({"plugin.py": PLUGIN_PY, "plugin.toml": PLUGIN_TOML})
    remote = _remote(payload)
    asyncio.run(install_plugin(tmp_path, remote, "源", getter=_getter_for(payload)))
    assert uninstall_plugin(tmp_path, "demo") is True
    assert not (tmp_path / "demo").exists()
    assert read_installed(tmp_path) == {}
    assert uninstall_plugin(tmp_path, "demo") is False


def test_uninstall_rejects_unsafe_id(tmp_path: Path) -> None:
    with pytest.raises(InstallError):
        uninstall_plugin(tmp_path, "../etc")


# ---- 抓取与 host 集成 ----


def test_fetch_all_sources_isolates_failure(tmp_path: Path) -> None:
    add_source(tmp_path, "好源", "https://good.example/p")
    add_source(tmp_path, "坏源", "https://bad.example/p")

    def getter(url: str, timeout: float, max_bytes: int) -> bytes:
        if "bad" in url:
            raise OSError("boom")
        return _index_bytes([])

    results = {r.source.name: r for r in asyncio.run(fetch_all_sources(tmp_path, getter=getter))}
    assert results["好源"].error is None
    assert results["坏源"].error is not None


def test_host_install_then_enable(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    from tgmonitor.core.config import Settings
    from tgmonitor.core.events import EventBus

    add_source(tmp_path, "源", "https://x.example/p")
    payload = _make_zip({"plugin.py": PLUGIN_PY, "plugin.toml": PLUGIN_TOML})
    entry = {
        "id": "demo",
        "name": "Demo",
        "version": "1.2.0",
        "artifact": {
            "url": "https://cdn.example.com/demo.zip",
            "sha256": hashlib.sha256(payload).hexdigest(),
            "size": len(payload),
        },
    }

    def getter(url: str, timeout: float, max_bytes: int) -> bytes:
        if url.endswith("index.json"):
            return _index_bytes([entry])
        return payload

    host = PluginHost(tmp_path, api_version="3.0.1")
    assert asyncio.run(host.install("demo", getter=getter)) is True
    assert "demo" in host.records()
    assert host.records()["demo"].state.value == "disabled"
    host.activate_all(
        EventBus(),
        app_services={"messages": AsyncMock(), "media": AsyncMock(), "channels": AsyncMock()},
        settings=Settings.for_test(),
    )
    assert host.enable("demo") is True
    assert host.records()["demo"].state.value == "active"
    assert asyncio.run(host.install("missing", getter=getter)) is False


def test_host_uninstall_disables_first(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    from tgmonitor.core.config import Settings
    from tgmonitor.core.events import EventBus

    payload = _make_zip({"plugin.py": PLUGIN_PY, "plugin.toml": PLUGIN_TOML})
    remote = _remote(payload)
    asyncio.run(install_plugin(tmp_path, remote, "源", getter=_getter_for(payload)))
    host = PluginHost(tmp_path)
    host.activate_all(
        EventBus(),
        app_services={"messages": AsyncMock(), "media": AsyncMock(), "channels": AsyncMock()},
        settings=Settings.for_test(),
    )
    assert host.enable("demo") is True
    assert host.uninstall("demo") is True
    assert not (tmp_path / "demo").exists()
    assert "demo" not in host.records()


def test_find_remote_and_update_available(tmp_path: Path) -> None:
    remote = _remote()
    results = (
        SourceFetchResult(source=PluginSource("s", "https://x.example/p"), plugins=(remote,)),
    )
    assert find_remote(results, "demo")[1] is remote
    assert find_remote(results, "nope") is None
    from tgmonitor.plugins.registry import InstalledPlugin

    assert update_available(InstalledPlugin("demo", "1.0.0", "s"), remote) is True
    assert update_available(InstalledPlugin("demo", "1.2.0", "s"), remote) is False


def test_singleton_host_exposes_source_api() -> None:
    assert hasattr(PLUGIN_HOST, "sources")
    assert hasattr(PLUGIN_HOST, "install")
    assert hasattr(PLUGIN_HOST, "uninstall")
    assert parse_version("3.0.1") > parse_version("3.0.0")


def test_archive_total_limit_constant_is_sane() -> None:
    assert MAX_TOTAL_UNCOMPRESSED > 0
