"""插件源签名验证 — 官方索引的 Ed25519 来源认证（3.0.2 阶段 A）。

背景：`registry.py` 的 `artifact.sha256` 与 zip 来自同一个源，只能保证「下载内容与
索引声明一致」，不能保证「索引本身可信」。本模块补上信任根：发布方用 Ed25519
私钥对**规范化后的索引字节**签名，宿主用编译进来的公钥验签；只有验签通过的
官方索引，其中的 hash 才被信任。信任链：`公钥 → index → hash → zip → 代码`。

设计约束：
- **零 Qt / 零 UI**：与 `registry.py` 同层，CLI / GUI 共用。
- **公钥编译进宿主**：不信任任何运行时下载的密钥；轮换靠多 key_id 白名单。
- **fail closed**：签名缺失 / 算法不支持 / key_id 不在白名单 / 验签失败，一律
  拒绝整个索引（由 `registry.py` 转成 `RegistryValidationError`）。
- **规范化是契约**：签名覆盖「去掉 `signature` 字段后、按 key 排序、无多余空白、
  UTF-8 编码」的 JSON 字节。发布端与宿主必须用完全相同的规范化函数，否则验签
  必然失败。发布端复用本文件的 `canonical_index_bytes()`（CI 里可 import）。
- **依赖**：`cryptography>=50.0`（本阶段从传递依赖提升为运行时直接依赖）。
"""

from __future__ import annotations

import base64
import json
import logging
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key

log = logging.getLogger(__name__)

# ---- 信任根 ----

# 算法白名单 — 只接受 Ed25519，拒绝其它算法名（含新增/拼写变体），防算法混淆。
SUPPORTED_ALGORITHMS = frozenset({"ed25519"})

# 编译进宿主的公钥表：key_id → PEM 字符串。
#
# 这是宿主侧唯一的信任根 — 只信任编译进来的公钥，绝不信任运行时下载的密钥。
# 对应私钥保存在发布平台的 protected Secret 中，永不进入本仓库。验签失败
# 一律 fail closed（由 `registry.py` 转成 `RegistryValidationError`）。
#
# 轮换：新 key_id 与旧 key_id 可同时保留一个版本周期，之后移除旧项。
TRUSTED_KEYS: dict[str, str] = {
    "tgmon-2026-12": (
        "-----BEGIN PUBLIC KEY-----\n"
        "MCowBQYDK2VwAyEAIak91gso9yGmYB10FMElBoBQoOj1xMHw15rgcGMEJQM=\n"
        "-----END PUBLIC KEY-----\n"
    ),
}

# 签名本身的长度（Ed25519 原始签名固定 64 字节）。
_SIGNATURE_BYTES = 64


class SignatureError(ValueError):
    """签名验证失败 — 上层转 `RegistryValidationError` 拒绝整个索引。"""


def canonical_index_bytes(payload: dict[str, Any]) -> bytes:
    """把索引 dict 规范化为签名覆盖的字节。

    规则（发布端与宿主共用，务必一致）：
    1. 去掉顶层 `signature` 字段本身（否则无法自签）；
    2. 顶层 key 按字典序排序；
    3. 紧凑分隔符（无多余空白）；
    4. `ensure_ascii=False`，UTF-8 编码。
    """
    unsigned = {k: v for k, v in payload.items() if k != "signature"}
    return json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def parse_signature(payload: dict[str, Any]) -> dict[str, str] | None:
    """从索引 dict 中取出并校验 `signature` 字段结构。

    schema 1 索引无此字段 → 返回 None（走旧行为，不验签）；
    schema 2 索引必须有合法的 `signature` 对象 → 否则抛 `SignatureError`。
    """
    raw = payload.get("signature")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise SignatureError("signature 必须是对象")
    algorithm = str(raw.get("algorithm", "")).strip().lower()
    key_id = str(raw.get("key_id", "")).strip()
    value = str(raw.get("value", "")).strip()
    if not algorithm or not key_id or not value:
        raise SignatureError("signature 缺 algorithm / key_id / value")
    return {"algorithm": algorithm, "key_id": key_id, "value": value}


def verify_index_signature(data: bytes, signature: dict[str, str]) -> None:
    """验证索引签名；失败抛 `SignatureError`。

    `data` 是索引原始字节，用于按同一规范化规则重算被签名的字节。
    """
    algorithm = signature["algorithm"]
    key_id = signature["key_id"]
    if algorithm not in SUPPORTED_ALGORITHMS:
        raise SignatureError(f"不支持的签名算法: {algorithm!r}")

    pem = TRUSTED_KEYS.get(key_id)
    if pem is None:
        raise SignatureError(f"未知签名 key_id: {key_id!r}")

    try:
        sig_bytes = base64.b64decode(signature["value"], validate=True)
    except Exception as exc:
        raise SignatureError("signature.value 不是合法 base64") from exc
    if len(sig_bytes) != _SIGNATURE_BYTES:
        raise SignatureError(f"签名长度不符: {len(sig_bytes)} != {_SIGNATURE_BYTES}")

    try:
        key = load_pem_public_key(pem.encode("utf-8"))
    except Exception as exc:
        raise SignatureError(f"内置公钥 {key_id!r} 非法") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise SignatureError(f"内置公钥 {key_id!r} 不是 Ed25519")

    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SignatureError("索引不是合法 UTF-8 JSON，无法验签") from exc
    if not isinstance(payload, dict):
        raise SignatureError("索引根节点不是对象，无法验签")

    try:
        key.verify(sig_bytes, canonical_index_bytes(payload))
    except InvalidSignature as exc:
        raise SignatureError(f"索引签名验证失败 (key_id={key_id!r})") from exc
    log.debug("插件索引验签通过: key_id=%s", key_id)
