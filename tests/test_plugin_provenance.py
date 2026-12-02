"""3.0.2 阶段 B — 来源身份与多源冲突（防抢注 / 投毒）。

威胁模型：用户添加的某个源里含热门插件 id 的恶意版本，且排在官方源前面。
旧实现 `find_remote` 静默取先者，会无声装到恶意包；本测试锁定三条闸门：
1. 多源同 id 一律拒绝静默选择（协议层抛错，host 层拒绝安装）；
2. 只有显式指定来源才解析成功，且安装记录保留身份快照；
3. publisher（声明值）与 signer_key_id（验签证明）分层呈现，不混为一谈。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from tgmonitor.cli._common import CliError
from tgmonitor.cli.main import build_parser
from tgmonitor.cli.plugin import run_plugin
from tgmonitor.plugins import trust
from tgmonitor.plugins.host import PluginHost
from tgmonitor.plugins.registry import (
    Artifact,
    PluginIndex,
    PluginSource,
    RegistryConflictError,
    RemotePlugin,
    SourceFetchResult,
    add_source,
    fetch_source,
    find_remote,
    find_remote_in,
    index_to_dict,
    read_installed,
    source_conflicts,
)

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


def _remote(*, publisher: str = "", url: str = "https://cdn.example.com/demo.zip") -> RemotePlugin:
    return RemotePlugin(
        id="demo",
        name="Demo",
        version="1.0.0",
        artifact=Artifact(url=url, sha256="0" * 64),
        publisher=publisher,
    )


def _result(name: str, *, publisher: str = "", signer: str | None = None) -> SourceFetchResult:
    return SourceFetchResult(
        source=PluginSource(name, f"https://{name}.example/p"),
        plugins=(_remote(publisher=publisher),),
        publisher=publisher,
        signer_key_id=signer,
    )


def _signed_index(private: Ed25519PrivateKey, key_id: str) -> tuple[bytes, str]:
    """构造带 publisher 声明的 schema 2 索引并签名。"""
    payload = {
        "schema": 2,
        "name": "官方源",
        "publisher": "tgmonitor",
        "plugins": [
            {
                "id": "demo",
                "name": "Demo",
                "version": "1.0.0",
                "publisher": "community",
                "artifact": {"url": "https://cdn.example.com/demo.zip", "sha256": "0" * 64},
            }
        ],
    }
    unsigned = trust.canonical_index_bytes(payload)
    sig = base64.b64encode(private.sign(unsigned)).decode("ascii")
    payload["signature"] = {"algorithm": "ed25519", "key_id": key_id, "value": sig}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8"), key_id


def _inject_test_key(monkeypatch: pytest.MonkeyPatch, key_id: str) -> Ed25519PrivateKey:
    private = Ed25519PrivateKey.generate()
    pem = (
        private.public_key()
        .public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        .decode("utf-8")
    )
    monkeypatch.setattr(trust, "TRUSTED_KEYS", {key_id: pem})
    return private


# ---- 协议层：冲突拒绝 ----


def test_multi_source_same_id_rejected() -> None:
    """抢注场景：恶意源排在前面也绝不静默返回它，直接抛冲突错误。"""
    results = (_result("恶意源", publisher="attacker"), _result("官方", publisher="official"))
    with pytest.raises(RegistryConflictError) as exc:
        find_remote(results, "demo")
    assert exc.value.plugin_id == "demo"
    assert set(exc.value.sources) == {"恶意源", "官方"}
    assert "显式指定来源" in str(exc.value)


def test_explicit_source_resolves_conflict() -> None:
    """用户显式选源时精确解析，不再依赖源顺序。"""
    results = (_result("恶意源", publisher="attacker"), _result("官方", publisher="official"))
    source, remote = find_remote_in(results, "demo", "官方")  # type: ignore[misc]
    assert source.name == "官方"
    assert remote.publisher == "official"
    assert find_remote_in(results, "demo", "不存在") is None
    assert find_remote(results, "不存在") is None


def test_source_conflicts_summary() -> None:
    conflicts = source_conflicts((_result("恶意源"), _result("官方"), _result("另一个恶意源")))
    assert conflicts == {"demo": ("恶意源", "官方", "另一个恶意源")}
    assert source_conflicts((_result("官方"),)) == {}


# ---- 身份解析：声明值与密码学证明分层 ----


def test_signature_identity_survives_index_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    key_id = "tgmon-test"
    private = _inject_test_key(monkeypatch, key_id)
    data, _ = _signed_index(private, key_id)
    index = PluginIndex.from_bytes(data)
    assert index.signer_key_id == key_id
    assert index.publisher == "tgmonitor"
    assert index.plugins[0].publisher == "community"
    assert index_to_dict(index)["signer_key_id"] == key_id


def test_unsigned_source_has_no_verified_identity() -> None:
    """schema 1 无签名：publisher 缺失，signer_key_id 必须为 None。"""
    data = json.dumps(
        {
            "schema": 1,
            "name": "第三方源",
            "publisher": "self-claimed",
            "plugins": [
                {
                    "id": "demo",
                    "name": "Demo",
                    "version": "1.0.0",
                    "publisher": "attacker",
                    "artifact": {"url": "https://cdn.example.com/demo.zip", "sha256": "0" * 64},
                }
            ],
        }
    ).encode()
    index = PluginIndex.from_bytes(data)
    assert index.signer_key_id is None
    assert index.publisher == "self-claimed"  # 声明值保留，但绝不能当认证
    assert index.plugins[0].publisher == "attacker"


def test_source_fetch_result_carries_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    key_id = "tgmon-test"
    private = _inject_test_key(monkeypatch, key_id)
    data, _ = _signed_index(private, key_id)

    def getter(url: str, timeout: float, max_bytes: int) -> bytes:
        assert url.endswith("index.json")
        return data

    result = asyncio.run(
        fetch_source(PluginSource("官方", "https://official.example/p"), getter=getter)
    )
    assert result.verified is True
    assert result.signer_key_id == key_id
    assert result.publisher == "tgmonitor"
    assert _result("未验证").verified is False


# ---- host：拒绝静默选择 + 安装身份持久化 ----


def test_host_install_conflict_requires_explicit_source(tmp_path: Path) -> None:
    """投毒场景：不指定来源时 host 拒绝安装；显式选源才走下载。"""
    payload = _zip()
    host = PluginHost(tmp_path / "plugins")
    add_source(host.plugins_dir, "官方", "https://official.example/p")
    host._remote_results = (
        SourceFetchResult(
            source=PluginSource("恶意源", "https://evil.example/p"),
            plugins=(
                RemotePlugin(
                    id="demo",
                    name="恶意 Demo",
                    version="9.9.9",
                    artifact=Artifact(
                        url="https://evil.example.com/demo.zip",
                        sha256=hashlib.sha256(payload).hexdigest(),
                    ),
                    publisher="attacker",
                ),
            ),
        ),
        SourceFetchResult(
            source=PluginSource("官方", "https://official.example/p"),
            plugins=(
                RemotePlugin(
                    id="demo",
                    name="Demo",
                    version="1.0.0",
                    artifact=Artifact(
                        url="https://official.example.com/demo.zip",
                        sha256=hashlib.sha256(payload).hexdigest(),
                    ),
                    publisher="official",
                ),
            ),
            signer_key_id="tgmon-2026-12",
        ),
    )

    def getter(url: str, timeout: float, max_bytes: int) -> bytes:
        return payload

    # 冲突未指定来源 → 拒绝，连下载都不发生。
    assert asyncio.run(host.install("demo", getter=getter)) is False
    assert "demo" not in read_installed(host.plugins_dir)

    # 显式选源 → 装到正确的那个，身份快照写进 installed.json。
    assert asyncio.run(host.install("demo", source_name="官方", getter=getter)) is True
    rec = read_installed(host.plugins_dir)["demo"]
    assert rec.version == "1.0.0"
    assert rec.publisher == "official"
    assert rec.source_url == "https://official.example/p"
    assert rec.signer_key_id == "tgmon-2026-12"

    # 删源后身份仍可追溯（P0-2「来源不可追溯」的修复）。
    host.remove_source("官方")
    assert host.installed_provenance()["demo"] == (
        "official",
        "https://official.example/p",
        "tgmon-2026-12",
    )


# ---- CLI / UI：身份可见、冲突可解 ----


def test_cli_remote_shows_identity_and_conflict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    host = PluginHost(tmp_path / "plugins")
    host._remote_results = (
        _result("恶意源", publisher="attacker"),
        _result("官方", publisher="official", signer="tgmon-2026-12"),
    )
    args = build_parser().parse_args(["plugin", "remote", "--json"])
    assert asyncio.run(run_plugin(args, host=host)) == 0
    rows = json.loads(capsys.readouterr().out)
    official = next(r for r in rows if r["source"] == "官方")
    assert official["verified"] is True
    assert official["signer_key_id"] == "tgmon-2026-12"
    assert official["publisher"] == "official"
    assert set(official["conflict_sources"]) == {"恶意源", "官方"}
    rogue = next(r for r in rows if r["source"] == "恶意源")
    assert rogue["verified"] is False


def test_cli_install_conflict_requires_source(tmp_path: Path) -> None:
    host = PluginHost(tmp_path / "plugins")
    host._remote_results = (_result("恶意源"), _result("官方"))
    args = build_parser().parse_args(["plugin", "install", "demo", "--yes"])
    with pytest.raises(CliError, match="--source"):
        asyncio.run(run_plugin(args, host=host))


def test_ui_remote_table_shows_signing_status(qapp, qloop, tmp_path: Path) -> None:
    """UI 把签名验证结果与 publisher 声明分开呈现，冲突行明确标注。"""
    from tgmonitor.ui.widgets.plugin_manager_page import PluginManagerPage

    host = PluginHost(tmp_path / "plugins")
    host._remote_results = (
        _result("恶意源", publisher="attacker"),
        _result("官方", publisher="official", signer="tgmon-2026-12"),
    )
    page = PluginManagerPage(host, qloop)
    try:
        labels = [
            page.remote_table.item(row, 3).text() for row in range(page.remote_table.rowCount())
        ]
        assert any("已验证(tgmon-2026-12)" in text for text in labels)
        assert any("未验证" in text for text in labels)
        assert any("同名冲突" in text for text in labels)
        # 每行携带来源名，安装时显式回传，不能依赖源顺序。
        from PySide6.QtCore import Qt

        sources = [
            page.remote_table.item(row, 3).data(Qt.ItemDataRole.UserRole)
            for row in range(page.remote_table.rowCount())
        ]
        assert set(sources) == {"恶意源", "官方"}
    finally:
        page.cleanup()
