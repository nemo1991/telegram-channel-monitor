"""3.0.2 阶段 D — 官方插件源发布平台（构建 / 签名 / 官方源强制验签）。

覆盖：
1. 发布端与宿主共用规范化：产物索引能被宿主 `PluginIndex` 验签解析；
2. 可复现打包：同一插件两次打包字节完全一致；
3. 发布门禁：缺文件 / 目录名不符 / 未知能力 / 重复 id 一律拒绝；
4. 篡改产物：改索引任何字段 → 宿主验签失败；
5. 官方源识别：`is_official_source` 按 URL 判定，`fetch_source` 对官方源
   强制验签（schema 1 降级被拒），第三方源签名可选；
6. 端到端：从产物索引取 canary 插件 → 真实下载校验 → 安装 → 发现加载。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import tgmonitor.plugins.trust as trust
from tgmonitor.plugins.publish import (
    INDEX_FILENAME,
    PublishConfig,
    PublishError,
    build_plugin_zip,
    build_registry,
)
from tgmonitor.plugins.registry import (
    INDEX_SCHEMA,
    OFFICIAL_SOURCE_URL,
    PluginIndex,
    PluginSource,
    RegistryValidationError,
    fetch_source,
    is_official_source,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CANARY_DIR = REPO_ROOT / "plugins" / "registry_canary"
BASE_URL = "https://tgmon-plugins.tiarea.cn"
KEY_ID = "tgmon-2026-12"

PLUGIN_TOML = 'id = "demo"\nname = "Demo"\nversion = "1.0.0"\ncapabilities = ["events"]\n'
PLUGIN_PY = "class Demo:\n    def activate(self, ctx): pass\n    def deactivate(self): pass\n"


@pytest.fixture
def key_pair(monkeypatch: pytest.MonkeyPatch) -> Ed25519PrivateKey:
    """生成临时 Ed25519 密钥对，公钥注入宿主信任表（模拟 CI 真私钥配宿主公钥）。"""
    key = Ed25519PrivateKey.generate()
    pem = (
        key.public_key()
        .public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        .decode("ascii")
    )
    monkeypatch.setitem(trust.TRUSTED_KEYS, KEY_ID, pem)
    return key


def _config() -> PublishConfig:
    return PublishConfig(name="测试官方源", publisher="tgmonitor", base_url=BASE_URL, key_id=KEY_ID)


def _make_plugin_dir(root: Path, *, name: str = "demo", toml: str | None = None) -> Path:
    d = root / name
    d.mkdir(parents=True)
    (d / "plugin.py").write_text(PLUGIN_PY, encoding="utf-8")
    (d / "plugin.toml").write_text(toml or PLUGIN_TOML, encoding="utf-8")
    return d


# ---- 1. 发布端与宿主共用规范化 ----


def test_build_registry_index_passes_host_verification(
    key_pair: Ed25519PrivateKey, tmp_path: Path
) -> None:
    """产物索引用宿主解析器 + require_signature=True 验签通过。"""
    index_bytes, artifacts = build_registry(CANARY_DIR.parent, _config(), key_pair)
    parsed = PluginIndex.from_bytes(index_bytes, require_signature=True)
    assert parsed.schema == INDEX_SCHEMA
    assert parsed.signer_key_id == KEY_ID
    assert [p.id for p in parsed.plugins] == ["registry_canary"]
    assert INDEX_FILENAME in artifacts
    assert any(name.endswith(".zip") for name in artifacts)


def test_signed_index_artifact_urls_and_hashes_match(
    key_pair: Ed25519PrivateKey, tmp_path: Path
) -> None:
    """索引里每个 artifact 的 URL / sha256 / size 与产物字节一致。"""
    index_bytes, artifacts = build_registry(CANARY_DIR.parent, _config(), key_pair)
    parsed = PluginIndex.from_bytes(index_bytes, require_signature=True)
    for p in parsed.plugins:
        fname = p.artifact.url.rsplit("/", 1)[-1]
        data = artifacts[fname]
        assert p.artifact.sha256 == hashlib.sha256(data).hexdigest()
        assert p.artifact.size == len(data)
        assert p.artifact.url.startswith(BASE_URL)


# ---- 2. 可复现打包 ----


def test_build_plugin_zip_is_reproducible(tmp_path: Path) -> None:
    """同一插件连打两次字节一致（固定时间戳 / 顺序 / 压缩参数）。"""
    d = _make_plugin_dir(tmp_path)
    a = build_plugin_zip(d, BASE_URL)
    b = build_plugin_zip(d, BASE_URL)
    assert a.archive == b.archive
    assert a.remote.artifact.sha256 == hashlib.sha256(a.archive).hexdigest()


# ---- 3. 发布门禁 ----


def test_publish_rejects_missing_file(tmp_path: Path) -> None:
    d = _make_plugin_dir(tmp_path)
    (d / "plugin.toml").unlink()
    with pytest.raises(PublishError, match="缺 plugin.toml"):
        build_plugin_zip(d, BASE_URL)


def test_publish_rejects_dir_name_mismatch(tmp_path: Path) -> None:
    d = _make_plugin_dir(tmp_path, name="wrong_dir")
    with pytest.raises(PublishError, match="目录名.*不一致"):
        build_plugin_zip(d, BASE_URL)


def test_publish_rejects_unknown_capability(tmp_path: Path) -> None:
    toml = PLUGIN_TOML.replace('["events"]', '["events", "magic_power"]')
    d = _make_plugin_dir(tmp_path, toml=toml)
    with pytest.raises(PublishError, match="未知能力"):
        build_plugin_zip(d, BASE_URL)


def test_publish_rejects_extra_file(tmp_path: Path) -> None:
    d = _make_plugin_dir(tmp_path)
    (d / "secret.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PublishError, match="多余文件"):
        build_plugin_zip(d, BASE_URL)


def test_publish_rejects_duplicate_ids(tmp_path: Path) -> None:
    """索引里出现两个同 id 条目 → 拒绝生成（防同 id 多包混淆）。"""
    from tgmonitor.plugins.publish import build_index_payload

    d = _make_plugin_dir(tmp_path, name="demo")
    built = build_plugin_zip(d, BASE_URL)
    with pytest.raises(PublishError, match="插件 id 重复"):
        build_index_payload(_config(), (built, built))


# ---- 4. 篡改产物 ----


def test_tampered_index_rejected_by_host(key_pair: Ed25519PrivateKey, tmp_path: Path) -> None:
    """改索引任一字段 → 宿主验签失败（签名覆盖全部非 signature 字段）。"""
    index_bytes, _ = build_registry(CANARY_DIR.parent, _config(), key_pair)
    payload = json.loads(index_bytes)
    payload["name"] = "被篡改的源"
    tampered = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    with pytest.raises(RegistryValidationError, match="验签失败"):
        PluginIndex.from_bytes(tampered, require_signature=True)


def test_stripped_signature_rejected(key_pair: Ed25519PrivateKey) -> None:
    """去掉 signature 的 schema 2 索引被拒（缺签名）。"""
    index_bytes, _ = build_registry(CANARY_DIR.parent, _config(), key_pair)
    payload = json.loads(index_bytes)
    payload.pop("signature")
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    with pytest.raises(RegistryValidationError, match="验签失败|signature"):
        PluginIndex.from_bytes(raw, require_signature=True)


# ---- 5. 官方源识别与强制验签 ----


def test_is_official_source_by_url() -> None:
    """按 URL 判定官方源；名称可伪造，不作为依据。"""
    assert is_official_source(PluginSource("随便起名", OFFICIAL_SOURCE_URL))
    assert is_official_source(PluginSource("官方", BASE_URL + "/"))
    assert not is_official_source(PluginSource("tgmonitor 官方", "https://evil.example.com"))
    assert not is_official_source(PluginSource("官方", "https://tgmon-plugins.tiarea.cn.evil.com"))


def test_official_source_forces_signature() -> None:
    """官方源收到无签名 schema 1 索引 → 抓取结果带降级攻击错误。"""
    schema1 = json.dumps({"schema": 1, "name": "x", "plugins": []}, ensure_ascii=False).encode(
        "utf-8"
    )

    def getter(_url: str, _timeout: float, _max: int) -> bytes:
        return schema1

    official = PluginSource("官方", OFFICIAL_SOURCE_URL)
    result = asyncio.run(fetch_source(official, getter=getter))
    assert result.error is not None
    assert "降级攻击" in result.error


def test_third_party_source_allows_unsigned_schema1() -> None:
    """第三方源不强制验签，无签名 schema 1 索引可接受（UI 标未验证）。"""
    schema1 = json.dumps({"schema": 1, "name": "x", "plugins": []}, ensure_ascii=False).encode(
        "utf-8"
    )

    def getter(_url: str, _timeout: float, _max: int) -> bytes:
        return schema1

    third = PluginSource("第三方", "https://third.example.com")
    result = asyncio.run(fetch_source(third, getter=getter))
    assert result.error is None
    assert result.signer_key_id is None


def test_official_source_signed_index_accepted(key_pair: Ed25519PrivateKey) -> None:
    """官方源收到本平台签发的 schema 2 索引 → 验签通过、身份传播。"""
    index_bytes, _ = build_registry(CANARY_DIR.parent, _config(), key_pair)

    def getter(_url: str, _timeout: float, _max: int) -> bytes:
        return index_bytes

    result = asyncio.run(fetch_source(PluginSource("官方", OFFICIAL_SOURCE_URL), getter=getter))
    assert result.error is None
    assert result.signer_key_id == KEY_ID
    assert result.verified


# ---- 6. 端到端（产物索引 → 下载 → 安装 → 发现） ----


def test_end_to_end_install_from_published_index(
    key_pair: Ed25519PrivateKey, tmp_path: Path
) -> None:
    """从产物索引取 canary 插件：真实 zip 下载 → SHA256 → 安装 → 发现加载。"""
    from tgmonitor.plugins.host import PluginHost
    from tgmonitor.plugins.loader import discover_local

    index_bytes, artifacts = build_registry(CANARY_DIR.parent, _config(), key_pair)
    parsed = PluginIndex.from_bytes(index_bytes, require_signature=True)
    remote = parsed.plugins[0]

    def getter(url: str, _timeout: float, _max: int) -> bytes:
        # 现场抓取索引（host 从 sources.json 拼出 index_url）+ 下载 zip。
        if url.endswith(INDEX_FILENAME):
            return index_bytes
        return artifacts[url.rsplit("/", 1)[-1]]

    plugins_dir = tmp_path / "user_plugins"
    from tgmonitor.plugins.registry import add_source

    add_source(plugins_dir, "官方", OFFICIAL_SOURCE_URL)
    host = PluginHost(plugins_dir)
    ok = asyncio.run(host.install(remote.id, source_name="官方", getter=getter))
    assert ok, "从签名索引安装 canary 插件应成功"
    discovered = discover_local(plugins_dir)
    assert [d.manifest.id for d in discovered] == ["registry_canary"]
