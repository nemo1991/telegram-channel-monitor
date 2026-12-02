"""3.0.2 阶段 A — 插件索引 Ed25519 验签契约。

手法：测试内生成真实 Ed25519 密钥对，注入 `trust.TRUSTED_KEYS`，用真实
`registry.PluginIndex.from_bytes` 解析，不 mock 验签逻辑本身。覆盖：
验签成功 / 篡改拒绝 / 缺签名拒绝 / 未知 key_id / 算法混淆 / 降级攻击 /
规范化一致性 / schema 1 向后兼容。
"""

from __future__ import annotations

import base64
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_pem_public_key,
)

from tgmonitor.plugins import trust
from tgmonitor.plugins.registry import PluginIndex, RegistryValidationError

KEY_ID = "tgmon-2026-12"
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


def _keypair() -> tuple[Ed25519PrivateKey, str]:
    private = Ed25519PrivateKey.generate()
    pem = (
        private.public_key()
        .public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        .decode("utf-8")
    )
    return private, pem


def _signed_index(
    private: Ed25519PrivateKey,
    *,
    plugin: dict = PLUGIN,
    key_id: str = KEY_ID,
    algorithm: str = "ed25519",
    extra: dict | None = None,
) -> bytes:
    """构造 schema 2 索引并用 `private` 对规范化字节签名。"""
    payload: dict = {
        "schema": 2,
        "name": "官方源",
        "plugins": [plugin],
        "updated_at": "2026-12-01T00:00:00Z",
    }
    if extra:
        payload.update(extra)
    unsigned = trust.canonical_index_bytes(payload)
    sig = base64.b64encode(private.sign(unsigned)).decode("ascii")
    payload["signature"] = {"algorithm": algorithm, "key_id": key_id, "value": sig}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


@pytest.fixture
def trusted(monkeypatch: pytest.MonkeyPatch):
    """注入一对测试密钥，返回私钥；退出时自动还原 TRUSTED_KEYS。"""
    private, pem = _keypair()
    monkeypatch.setattr(trust, "TRUSTED_KEYS", {KEY_ID: pem})
    return private


# ---- 规范化 ----


def test_canonical_bytes_ignore_key_order_and_signature() -> None:
    a = {"b": 2, "a": 1, "signature": {"x": 1}}
    b = {"a": 1, "b": 2, "signature": {"y": 2}}
    assert trust.canonical_index_bytes(a) == trust.canonical_index_bytes(b)
    assert b"signature" not in trust.canonical_index_bytes(a)


def test_canonical_bytes_preserve_unicode() -> None:
    raw = trust.canonical_index_bytes({"name": "官方源"})
    assert "官方源".encode() in raw


# ---- 验签成功 ----


def test_schema2_signed_index_accepted(trusted: Ed25519PrivateKey) -> None:
    idx = PluginIndex.from_bytes(_signed_index(trusted))
    assert idx.schema == 2
    assert idx.name == "官方源"
    assert len(idx.plugins) == 1
    assert idx.plugins[0].id == "demo"


def test_schema2_signature_extra_fields_tolerated(trusted: Ed25519PrivateKey) -> None:
    """发布端可加元数据（publisher/license/homepage）；只要被签名覆盖即可。"""
    plugin = {**PLUGIN, "publisher": "community", "license": "MIT"}
    idx = PluginIndex.from_bytes(_signed_index(trusted, plugin=plugin))
    assert idx.plugins[0].id == "demo"


# ---- 验签失败：fail closed ----


def test_schema2_tampered_plugin_rejected(trusted: Ed25519PrivateKey) -> None:
    """攻击者把 hash 换成自己的——签名不再匹配，整个索引拒绝。"""
    data = _signed_index(trusted)
    payload = json.loads(data)
    payload["plugins"][0]["artifact"]["sha256"] = "f" * 64
    with pytest.raises(RegistryValidationError, match="验签失败"):
        PluginIndex.from_bytes(json.dumps(payload).encode("utf-8"))


def test_schema2_missing_signature_rejected(trusted: Ed25519PrivateKey) -> None:
    payload = {"schema": 2, "name": "官方源", "plugins": [PLUGIN]}
    with pytest.raises(RegistryValidationError, match="必须带 signature"):
        PluginIndex.from_bytes(json.dumps(payload).encode("utf-8"))


def test_schema2_wrong_signature_value_rejected(trusted: Ed25519PrivateKey) -> None:
    data = _signed_index(trusted)
    payload = json.loads(data)
    payload["signature"]["value"] = base64.b64encode(b"\x00" * 64).decode()
    with pytest.raises(RegistryValidationError, match="验签失败"):
        PluginIndex.from_bytes(json.dumps(payload).encode("utf-8"))


def test_schema2_unknown_key_id_rejected(trusted: Ed25519PrivateKey) -> None:
    data = _signed_index(trusted, key_id="rogue-2030")
    with pytest.raises(RegistryValidationError, match="未知签名 key_id"):
        PluginIndex.from_bytes(data)


def test_schema2_unsupported_algorithm_rejected(trusted: Ed25519PrivateKey) -> None:
    data = _signed_index(trusted, algorithm="rsa-sha256")
    with pytest.raises(RegistryValidationError, match="不支持的签名算法"):
        PluginIndex.from_bytes(data)


def test_schema2_malformed_base64_rejected(trusted: Ed25519PrivateKey) -> None:
    data = _signed_index(trusted)
    payload = json.loads(data)
    payload["signature"]["value"] = "!!!not-base64!!!"
    with pytest.raises(RegistryValidationError, match="base64"):
        PluginIndex.from_bytes(json.dumps(payload).encode("utf-8"))


def test_schema2_wrong_signature_length_rejected(trusted: Ed25519PrivateKey) -> None:
    data = _signed_index(trusted)
    payload = json.loads(data)
    payload["signature"]["value"] = base64.b64encode(b"\x01\x02\x03").decode()
    with pytest.raises(RegistryValidationError, match="签名长度"):
        PluginIndex.from_bytes(json.dumps(payload).encode("utf-8"))


# ---- 降级攻击 ----


def test_schema1_accepted_without_signature() -> None:
    """schema 1（3.0.1）向后兼容：无签名索引仍可读。"""
    data = json.dumps({"schema": 1, "name": "旧源", "plugins": [PLUGIN]}).encode()
    idx = PluginIndex.from_bytes(data)
    assert idx.schema == 1
    assert idx.plugins[0].id == "demo"


def test_schema1_rejected_when_signature_required() -> None:
    """内置官方源要求签名时，攻击者把 schema 2 降级成 1 也必须拒绝。"""
    data = json.dumps({"schema": 1, "name": "官方源", "plugins": [PLUGIN]}).encode()
    with pytest.raises(RegistryValidationError, match="降级攻击"):
        PluginIndex.from_bytes(data, require_signature=True)


def test_signed_schema2_passes_when_signature_required(trusted: Ed25519PrivateKey) -> None:
    idx = PluginIndex.from_bytes(_signed_index(trusted), require_signature=True)
    assert idx.schema == 2


# ---- 信任根守护 ----


def test_builtin_trusted_keys_are_valid_ed25519() -> None:
    """内置公钥表守护：每个 key_id 都必须映射到一把合法 Ed25519 公钥。

    防止轮换时填错 PEM / 误清空信任根，导致官方源永远无法验签（fail closed）
    或信任根被静默替换。
    """
    assert trust.TRUSTED_KEYS, "内置公钥表不能为空"
    for key_id, pem in trust.TRUSTED_KEYS.items():
        assert key_id and key_id.strip() == key_id, f"非法 key_id: {key_id!r}"
        key = load_pem_public_key(pem.encode("utf-8"))
        assert isinstance(key, Ed25519PublicKey), f"{key_id} 不是 Ed25519 公钥"


# ---- 公钥表为空时 fail closed ----


def test_no_trusted_keys_rejects_signed_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """公钥表被清空时（如紧急撤销），带签名的官方索引因未知 key_id 被拒。"""
    private, _ = _keypair()
    monkeypatch.setattr(trust, "TRUSTED_KEYS", {})
    with pytest.raises(RegistryValidationError, match="未知签名 key_id"):
        PluginIndex.from_bytes(_signed_index(private))


# ---- 发布端规范化可复现 ----


def test_publisher_can_sign_with_shared_canonicalizer(trusted: Ed25519PrivateKey) -> None:
    """模拟发布端：用同一 canonical_index_bytes 签名，宿主验签必过。"""
    private = trusted
    payload = {
        "schema": 2,
        "name": "官方源",
        "plugins": [PLUGIN],
        "updated_at": "2026-12-01T00:00:00Z",
    }
    unsigned = trust.canonical_index_bytes(payload)
    sig = base64.b64encode(private.sign(unsigned)).decode()
    payload["signature"] = {
        "algorithm": "ed25519",
        "key_id": KEY_ID,
        "value": sig,
    }
    idx = PluginIndex.from_bytes(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    assert idx.plugins[0].version == "1.2.0"
