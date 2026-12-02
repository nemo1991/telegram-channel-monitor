"""插件索引发布端 — 构建可复现的 schema 2 索引并签名（3.0.2 阶段 D）。

职责边界：本模块只在**发布平台**（GitHub Actions）里运行，宿主运行时不 import
它。它和宿主共用 `trust.canonical_index_bytes()` 与 `registry.PluginIndex`，从源头
保证「发布端签的字节」与「宿主验的字节」是同一套规则——杜绝两套实现漂移导致
验签必然失败。

设计约束：
- **零 Qt / 零 UI**：与 `registry.py` / `trust.py` 同层，满足架构守护。
- **可复现打包**：zip 固定时间戳 / 固定条目顺序 / 固定压缩参数，同一份输入
  必然产出同一份字节与 sha256（审计可复现，避免「CI 签的和本地验的不一致」）。
- **发布前自验**：`build_registry()` 产出索引后立刻用宿主的
  `PluginIndex.from_bytes(require_signature=True)` 验一遍，验不过直接抛错，
  绝不产出「宿主拒收」的索引。
- **签名私钥只在调用方内存**：本模块只接受已加载的 `Ed25519PrivateKey`，不读
  文件、不读环境变量、不打印私钥；私钥由 CLI 从 Secret 加载后传入。

产物布局（`output_dir`）：
    index.json                 schema 2 索引（signature 内联）
    <id>-<version>.zip         每个插件一个包
    index.html                 由 CLI 从 site/ 模板复制（本模块不管站点）
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import tomllib
import zipfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tgmonitor.plugins.manifest import (
    PLUGIN_API_VERSION,
    PluginManifest,
)
from tgmonitor.plugins.registry import (
    INDEX_SCHEMA,
    MAX_ARCHIVE_BYTES,
    SAFE_ID_RE,
    Artifact,
    PluginIndex,
    RegistryValidationError,
    RemotePlugin,
    index_to_dict,
)
from tgmonitor.plugins.trust import SUPPORTED_ALGORITHMS, canonical_index_bytes

log = logging.getLogger(__name__)

# zip 固定时间戳（DOS 时间下限 1980-01-01）；不固定会导致每次打包 sha256 变化。
_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
_REQUIRED_FILES = ("plugin.py", "plugin.toml")
# 索引文件名（宿主 PluginSource.index_url 自动拼这个末段）。
INDEX_FILENAME = "index.json"


class PublishError(ValueError):
    """发布构建失败 — CLI 转成非零退出码，流水线中止，不产出半成品。"""


@dataclass(frozen=True)
class PublishConfig:
    """一次发布的静态配置（由 CLI 从参数构造）。"""

    name: str
    publisher: str
    base_url: str  # 站点根 URL，artifact URL = <base_url>/<id>-<version>.zip
    key_id: str

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise PublishError("索引 name 不能为空")
        if not self.publisher.strip():
            raise PublishError("publisher 不能为空")
        if not self.base_url.rstrip("/").startswith("https://"):
            raise PublishError("base_url 必须是 HTTPS URL")
        if not self.key_id.strip():
            raise PublishError("key_id 不能为空")
        # 算法白名单当前只有 ed25519；key_id 与算法名无关，这里只防空白 key_id。
        if not SUPPORTED_ALGORITHMS:
            raise PublishError("签名算法白名单为空")


@dataclass(frozen=True)
class BuiltPlugin:
    """一个插件的构建产物：包字节 + 对应的索引条目。"""

    artifact_name: str
    archive: bytes
    remote: RemotePlugin


def _read_plugin_files(plugin_dir: Path) -> dict[str, bytes]:
    """读取插件目录的两个必需文件；多余文件一律拒绝（官方源只发两个文件）。"""
    if not plugin_dir.is_dir():
        raise PublishError(f"插件目录不存在: {plugin_dir}")
    files: dict[str, bytes] = {}
    for name in _REQUIRED_FILES:
        path = plugin_dir / name
        if not path.is_file():
            raise PublishError(f"插件 {plugin_dir.name} 缺 {name}")
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise PublishError(f"读取 {path} 失败: {exc}") from exc
        if len(data) > MAX_ARCHIVE_BYTES:
            raise PublishError(f"插件文件 {name} 超过 {MAX_ARCHIVE_BYTES} 字节")
        files[name] = data
    extras = sorted(
        p.name for p in plugin_dir.iterdir() if p.is_file() and p.name not in _REQUIRED_FILES
    )
    if extras:
        raise PublishError(f"插件 {plugin_dir.name} 含多余文件: {', '.join(extras)}")
    return files


def _manifest_from(files: dict[str, bytes]) -> PluginManifest:
    """解析并校验 manifest — 官方源发布门禁，比宿主发现层更严（fail closed）。"""
    try:
        raw = tomllib.loads(files["plugin.toml"].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PublishError(f"plugin.toml 解析失败: {exc}") from exc
    try:
        manifest = PluginManifest.from_dict(raw)
    except ValueError as exc:
        raise PublishError(f"plugin.toml 非法: {exc}") from exc
    if not SAFE_ID_RE.fullmatch(manifest.id):
        raise PublishError(f"插件 id 不安全: {manifest.id!r}")
    if not manifest.version.strip():
        raise PublishError(f"插件 {manifest.id} 缺 version")
    unknown = manifest.unknown_capabilities()
    if unknown:
        raise PublishError(f"插件 {manifest.id} 声明未知能力: {', '.join(unknown)}")
    if not manifest.is_compatible(PLUGIN_API_VERSION):
        raise PublishError(
            f"插件 {manifest.id} 需要 API >= {manifest.min_app_version}, "
            f"当前契约 {PLUGIN_API_VERSION}"
        )
    return manifest


def build_plugin_zip(plugin_dir: Path, base_url: str) -> BuiltPlugin:
    """把一个插件目录打包为可复现 zip，并生成索引条目。

    `plugin_dir` 的目录名必须与 manifest.id 一致（防止「目录 A 装出插件 B」式的
    发布混乱）；zip 内固定平铺两个文件，条目按 `_REQUIRED_FILES` 顺序写入。
    """
    files = _read_plugin_files(plugin_dir)
    manifest = _manifest_from(files)
    if plugin_dir.name != manifest.id:
        raise PublishError(f"插件目录名 {plugin_dir.name!r} 与 manifest.id {manifest.id!r} 不一致")

    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for name in _REQUIRED_FILES:
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3  # Unix：让 external_attr 的 permission 位生效
            info.external_attr = 0o644 << 16
            zf.writestr(info, files[name])
    archive = buf.getvalue()

    artifact_name = f"{manifest.id}-{manifest.version}.zip"
    digest = hashlib.sha256(archive).hexdigest()
    remote = RemotePlugin(
        id=manifest.id,
        name=manifest.name or manifest.id,
        version=manifest.version,
        description=manifest.description,
        min_app_version=manifest.min_app_version,
        capabilities=manifest.capabilities,
        publisher="",  # 顶层 publisher 是源级声明，条目级从 manifest 无可信值
        artifact=Artifact(
            url=f"{base_url.rstrip('/')}/{artifact_name}",
            sha256=digest,
            size=len(archive),
        ),
    )
    return BuiltPlugin(artifact_name=artifact_name, archive=archive, remote=remote)


def build_index_payload(config: PublishConfig, plugins: tuple[BuiltPlugin, ...]) -> dict[str, Any]:
    """生成 schema 2 索引草稿（无 signature 字段），供签名与规范化。"""
    ids = [p.remote.id for p in plugins]
    if len(ids) != len(set(ids)):
        raise PublishError("插件 id 重复，拒绝生成索引")
    payload: dict[str, Any] = {
        "schema": INDEX_SCHEMA,
        "name": config.name,
        "publisher": config.publisher,
        "plugins": [
            {
                "id": p.remote.id,
                "name": p.remote.name,
                "version": p.remote.version,
                "description": p.remote.description,
                "min_app_version": p.remote.min_app_version,
                "capabilities": list(p.remote.capabilities),
                "artifact": {
                    "url": p.remote.artifact.url,
                    "sha256": p.remote.artifact.sha256,
                    "size": p.remote.artifact.size,
                },
            }
            for p in sorted(plugins, key=lambda built: built.remote.id)
        ],
    }
    return payload


def sign_index_payload(
    payload: dict[str, Any], private_key: Ed25519PrivateKey, key_id: str
) -> bytes:
    """对规范化索引字节签名，返回带内联 signature 的最终 JSON 字节。

    签名覆盖的是「去掉 signature 后的规范化字节」——与宿主
    `verify_index_signature()` 完全同一函数；此处先签再加字段，自洽。
    """
    if "signature" in payload:
        raise PublishError("索引草稿不应预置 signature 字段")
    canonical = canonical_index_bytes(payload)
    signature_b64 = base64.b64encode(private_key.sign(canonical)).decode("ascii")
    signed = dict(payload)
    signed["signature"] = {
        "algorithm": next(iter(SUPPORTED_ALGORITHMS)),
        "key_id": key_id,
        "value": signature_b64,
    }
    # 序列化规则与 canonical_index_bytes 一致（sort_keys + 紧凑 + UTF-8）。
    # 宿主验签时重新规范化原始字节，排版差异不影响签名有效性。
    return json.dumps(signed, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def build_registry(
    plugins_dir: Path, config: PublishConfig, private_key: Ed25519PrivateKey
) -> tuple[bytes, dict[str, bytes]]:
    """构建完整发布产物：(签名索引字节, {文件名: 字节})。

    产出前用**宿主解析器**验签自测（`require_signature=True`）：验不过直接抛
    `PublishError`，绝不落盘半成品。这是「发布端签名与宿主验签一致」的可执行
    证明，而不是靠文档约定。
    """
    candidates = sorted(
        p for p in plugins_dir.iterdir() if p.is_dir() and not p.name.startswith(".")
    )
    if not candidates:
        raise PublishError(f"插件目录 {plugins_dir} 下没有可发布的插件")
    built = tuple(build_plugin_zip(p, config.base_url) for p in candidates)

    payload = build_index_payload(config, built)
    index_bytes = sign_index_payload(payload, private_key, config.key_id)

    # 自验：复用宿主解析 + 验签 + 条目校验，等价于宿主「点刷新」的路径。
    try:
        parsed = PluginIndex.from_bytes(index_bytes, require_signature=True)
    except RegistryValidationError as exc:
        raise PublishError(f"发布自验失败：宿主拒绝本索引: {exc}") from exc
    if parsed.signer_key_id != config.key_id:
        raise PublishError("发布自验失败：宿主解析出的签名者与配置不一致")
    if len(parsed.plugins) != len(built) or index_to_dict(parsed)["schema"] != INDEX_SCHEMA:
        raise PublishError("发布自验失败：宿主解析出的插件数量或 schema 不符")

    artifacts = {INDEX_FILENAME: index_bytes}
    artifacts.update({b.artifact_name: b.archive for b in built})
    log.info("发布构建完成: %d 个插件, 索引 %d 字节", len(built), len(index_bytes))
    return index_bytes, artifacts


def write_artifacts(output_dir: Path, artifacts: dict[str, bytes]) -> None:
    """写产物到目录（调用方负责传空目录 / 清理旧产物）。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    for name, data in artifacts.items():
        if name != Path(name).name:
            raise PublishError(f"产物文件名不安全: {name!r}")
        (output_dir / name).write_bytes(data)
