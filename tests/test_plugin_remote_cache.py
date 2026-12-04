"""远端索引缓存持久化契约 —— CLI 无状态进程也能列远端插件。

手法:测试内生成真实 Ed25519 密钥对并注入信任表,用真实
`PluginIndex.from_bytes` 验签;缓存文件读写都在 tmp_path。覆盖:往返一致、
篡改缓存 fail-closed、损坏容错、删源不复活、stale 跨进程保留。
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from tgmonitor.plugins import trust
from tgmonitor.plugins.host import PluginHost
from tgmonitor.plugins.registry import (
    REMOTE_CACHE_FILE,
    PluginIndex,
    PluginSource,
    SourceFetchResult,
    add_source,
    read_remote_cache,
    write_remote_cache,
)

KEY_ID = "tgmon-2026-12"
OFFICIAL_URL = "https://tgmon-plugins.tiarea.cn"
PLUGIN = {
    "id": "demo",
    "name": "Demo",
    "version": "1.2.0",
    "artifact": {
        "url": "https://cdn.example.com/demo.zip",
        "sha256": "0" * 64,
        "size": 4096,
    },
}


@pytest.fixture
def trusted(monkeypatch: pytest.MonkeyPatch) -> Ed25519PrivateKey:
    private = Ed25519PrivateKey.generate()
    pem = (
        private.public_key()
        .public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        .decode("utf-8")
    )
    monkeypatch.setitem(trust.TRUSTED_KEYS, KEY_ID, pem)
    return private


def _signed_index(private: Ed25519PrivateKey, *, version: str = "1.2.0") -> bytes:
    payload: dict = {
        "schema": 2,
        "name": "官方源",
        "publisher": "tgmonitor",
        "plugins": [{**PLUGIN, "version": version}],
    }
    unsigned = trust.canonical_index_bytes(payload)
    sig = base64.b64encode(private.sign(unsigned)).decode("ascii")
    payload["signature"] = {"algorithm": "ed25519", "key_id": KEY_ID, "value": sig}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _official_source() -> PluginSource:
    return PluginSource("official", OFFICIAL_URL)


def test_cache_round_trip_preserves_identity(tmp_path: Path, trusted: Ed25519PrivateKey) -> None:
    raw = _signed_index(trusted)
    add_source(tmp_path, "official", OFFICIAL_URL)
    index = PluginIndex.from_bytes(raw, require_signature=True)
    write_remote_cache(
        tmp_path,
        (
            SourceFetchResult(
                source=_official_source(),
                plugins=index.plugins,
                publisher=index.publisher,
                signer_key_id=index.signer_key_id,
                raw_index=raw,
            ),
        ),
    )

    cached = read_remote_cache(tmp_path)
    assert len(cached) == 1
    assert cached[0].verified
    assert cached[0].signer_key_id == KEY_ID
    assert cached[0].publisher == "tgmonitor"
    assert [p.id for p in cached[0].plugins] == ["demo"]
    assert cached[0].raw_index == raw
    assert cached[0].stale is False


def test_tampered_cache_fails_closed(tmp_path: Path, trusted: Ed25519PrivateKey) -> None:
    """改缓存里的索引但保留旧签名 —— 官方源必须重新验签失败并丢弃该源。"""
    tampered = json.loads(_signed_index(trusted))
    tampered["plugins"][0]["version"] = "9.9.9"
    add_source(tmp_path, "official", OFFICIAL_URL)
    write_remote_cache(
        tmp_path,
        (
            SourceFetchResult(
                source=_official_source(),
                raw_index=json.dumps(tampered).encode("utf-8"),
            ),
        ),
    )
    assert read_remote_cache(tmp_path) == ()


def test_corrupt_cache_is_ignored(tmp_path: Path) -> None:
    (tmp_path / REMOTE_CACHE_FILE).write_text("{not json", encoding="utf-8")
    assert read_remote_cache(tmp_path) == ()


def test_removed_source_is_not_revived(tmp_path: Path, trusted: Ed25519PrivateKey) -> None:
    write_remote_cache(
        tmp_path,
        (SourceFetchResult(source=_official_source(), raw_index=_signed_index(trusted)),),
    )
    # 没有写 sources.json —— 已删除的源不得从缓存复活
    assert read_remote_cache(tmp_path) == ()


def test_stale_and_error_survive_restart(tmp_path: Path, trusted: Ed25519PrivateKey) -> None:
    raw = _signed_index(trusted)
    add_source(tmp_path, "official", OFFICIAL_URL)
    index = PluginIndex.from_bytes(raw, require_signature=True)
    write_remote_cache(
        tmp_path,
        (
            SourceFetchResult(
                source=_official_source(),
                plugins=index.plugins,
                signer_key_id=index.signer_key_id,
                raw_index=raw,
                error="暂时不可用",
                stale=True,
            ),
        ),
    )
    cached = read_remote_cache(tmp_path)
    assert cached[0].stale is True
    assert cached[0].error == "暂时不可用"
    assert cached[0].verified, "身份来自重新验签,不缓存 verified 标记"


def test_host_loads_cache_on_init(tmp_path: Path, trusted: Ed25519PrivateKey) -> None:
    """模拟 CLI 新进程:构造新 host 就能读到上次 refresh 的结果。"""
    raw = _signed_index(trusted)
    add_source(tmp_path, "official", OFFICIAL_URL)
    index = PluginIndex.from_bytes(raw, require_signature=True)
    write_remote_cache(
        tmp_path,
        (
            SourceFetchResult(
                source=_official_source(),
                plugins=index.plugins,
                signer_key_id=index.signer_key_id,
                raw_index=raw,
            ),
        ),
    )
    host = PluginHost(tmp_path)
    results = host.remote_results()
    assert len(results) == 1
    assert [p.id for p in results[0].plugins] == ["demo"]
