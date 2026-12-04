"""插件源协议 — HTTPS `index.json` 索引 + zip 包下载安装（3.0.1）。

本模块是 3.0.1「添加源 / 从源安装插件」的**协议层**，与 `loader.py`（发现）、
`host.py`（生命周期）平级。约束：

- **零 Qt / 零 UI**：CLI 与 GUI 共用同一套实现；放在 `plugins/` 下天然满足
  `tests/test_architecture.py` 的 AST 守护（core/plugins 顶层不 import Qt）。
- **可信边界**：源索引与 zip 包都是外部不可信输入。只接受 HTTPS、强制 SHA256、
  限制索引/包/解压总量与条目数、拒绝 zip-slip / 符号链接 / 绝对路径，
  安装目录原子替换且失败回滚。任何校验失败抛 `RegistryError` 子类，由
  上层（host / CLI / UI）转成用户可见的失败提示。
- **不新增依赖**：`urllib.request` + `zipfile` + `hashlib`，标准库足够；
  `uv.lock` 与 PyInstaller 打包清单零改动。网络调用经 `asyncio.to_thread`
  包装成 async，不阻塞 CLI 的事件循环或 GUI 的 qasync 主循环。

目录约定（`<user_data_dir>/plugins/` 下，与既有文件平级）：
    sources.json     {"sources": [{"name": ..., "url": ...}]}
    installed.json   {"<id>": {"version": ..., "source": ..., "artifact_url": ..., "sha256": ...}}

`installed.json` 只记录「从哪个源装了哪个版本」，用于 UI 展示与更新提示；
插件启用状态仍只由 `enabled.json` 决定，配置仍只由 `config.json` 决定
—— 不把三套真源混在一起。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import re
import shutil
import tempfile
import tomllib
import urllib.request
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from tgmonitor import __version__
from tgmonitor.plugins.config import _atomic_write_json, _read_json
from tgmonitor.plugins.manifest import PLUGIN_API_VERSION, PluginManifest, parse_version
from tgmonitor.plugins.trust import SignatureError, parse_signature, verify_index_signature

log = logging.getLogger(__name__)

# ---- 协议常量 ----

INDEX_SCHEMA = 2  # 当前支持的索引 schema（3.0.2 加入签名；schema 1 仍兼容读取）
SUPPORTED_SCHEMAS = (1, 2)
SOURCES_FILE = "sources.json"
INSTALLED_FILE = "installed.json"
REMOTE_CACHE_FILE = "remote_cache.json"
REMOTE_CACHE_VERSION = 1
DEFAULT_INDEX_NAME = "index.json"
# Cloudflare 等 CDN 会拦 urllib 默认的 `Python-urllib/<ver>` UA（实测 403），
# 必须显式带产品标识。阶段 D 的 smoke 已踩过同一坑，协议层同样要带。
USER_AGENT = f"tgmonitor/{__version__}"

# 内置官方源（3.0.2 阶段 D）：宿主只信任编译进来的这一个官方源，且强制验签。
# 用户仍可添加任意第三方源，但第三方源签名可选、UI 标「未验证」。
OFFICIAL_SOURCE_NAME = "tgmonitor 官方"
OFFICIAL_SOURCE_URL = "https://tgmon-plugins.tiarea.cn"

MAX_INDEX_BYTES = 1 * 1024 * 1024  # 索引最大 1 MiB
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024  # 单个 zip 包最大 50 MiB
MAX_TOTAL_UNCOMPRESSED = 200 * 1024 * 1024  # 解压总量上限（压缩炸弹防护）
MAX_ENTRIES = 500  # zip 条目数上限
FETCH_TIMEOUT = 30.0  # 单次连接 / 读取超时（秒）

# 安装目录名 = manifest.id，必须能安全用作路径片段。比 manifest 的正则更严：
# 不能以点/连字符开头（避免 `.` / `..` 与隐藏目录），且禁止连续点。
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
# 源名称是给用户看的标签，允许中文；只挡控制字符 / 路径分隔符 / 首尾空白。
_BAD_SOURCE_NAME_RE = re.compile(r"[\x00-\x1f/\\]")

# 网络读取函数类型 — 测试可注入假实现，避免真实网络。
HttpGet = Callable[[str, float, int], bytes]


class RegistryError(Exception):
    """源协议 / 安装失败 — 上层统一捕获并呈现。"""


class RegistryFetchError(RegistryError):
    """网络读取失败（非 2xx / 超时 / 超过大小上限 / 非 HTTPS）。"""


class RegistryValidationError(RegistryError):
    """索引或插件包内容不符合协议。"""


class InstallError(RegistryError):
    """安装 / 卸载过程失败。"""


class RegistryConflictError(RegistryError):
    """同一插件 id 被多个源声明 — 拒绝「先到先得」的静默选择（防抢注 / 投毒）。

    攻击者只需把自己的源排在官方源前面，旧版 `find_remote` 就会静默装到恶意包。
    冲突时唯一允许的解析路径是调用方**显式指定源**（CLI `--source` / UI 选中行）。
    """

    def __init__(self, plugin_id: str, sources: tuple[str, ...]) -> None:
        self.plugin_id = plugin_id
        self.sources = sources
        super().__init__(f"插件 {plugin_id} 被多个源声明: {', '.join(sources)}；请显式指定来源")


# ---- 数据模型 ----


@dataclass(frozen=True)
class Artifact:
    """一个可下载插件包的描述。"""

    url: str
    sha256: str
    size: int = 0

    @classmethod
    def from_dict(cls, data: object) -> Artifact:
        if not isinstance(data, dict):
            raise RegistryValidationError("artifact 必须是对象")
        url = str(data.get("url", "")).strip()
        digest = str(data.get("sha256", "")).strip()
        if not is_https_url(url):
            raise RegistryValidationError(f"artifact.url 必须是 HTTPS URL: {url!r}")
        if not _SHA256_RE.fullmatch(digest):
            raise RegistryValidationError("artifact.sha256 必须是 64 位十六进制字符串")
        raw_size = data.get("size", 0)
        try:
            size = int(raw_size)
        except (TypeError, ValueError) as exc:
            raise RegistryValidationError("artifact.size 必须是整数") from exc
        if size < 0 or size > MAX_ARCHIVE_BYTES:
            raise RegistryValidationError(f"artifact.size 超出上限 {MAX_ARCHIVE_BYTES}")
        return cls(url=url, sha256=digest.lower(), size=size)


@dataclass(frozen=True)
class RemotePlugin:
    """索引中的一条可安装插件 — 字段与本地 `plugin.toml` 对齐。"""

    id: str
    name: str
    version: str
    artifact: Artifact
    description: str = ""
    min_app_version: str = "3.0.0"
    capabilities: tuple[str, ...] = field(default_factory=tuple)
    # 发布者身份（schema 2 可选字段）。注意：这是索引里的**声明值**，未经签名
    # 证明；真正的身份证据是承载该索引的源验签结果 `signer_key_id`（见
    # `SourceFetchResult`）。两者在 UI 必须分开呈现，不能把 publisher 当成认证。
    publisher: str = ""

    @classmethod
    def from_dict(cls, data: object) -> RemotePlugin:
        if not isinstance(data, dict):
            raise RegistryValidationError("插件条目必须是对象")
        pid = str(data.get("id", "")).strip()
        if not SAFE_ID_RE.fullmatch(pid):
            raise RegistryValidationError(f"插件 id 不合法或不安全: {pid!r}")
        artifact = Artifact.from_dict(data.get("artifact"))
        caps = data.get("capabilities", ())
        if isinstance(caps, list):
            caps = tuple(str(c) for c in caps)
        elif not isinstance(caps, tuple):
            caps = ()
        return cls(
            id=pid,
            name=str(data.get("name", "")) or pid,
            version=str(data.get("version", "0.1.0")),
            artifact=artifact,
            description=str(data.get("description", "")),
            min_app_version=str(data.get("min_app_version", "3.0.0")),
            capabilities=tuple(caps),
            publisher=str(data.get("publisher", "")).strip(),
        )


@dataclass(frozen=True)
class PluginIndex:
    """一个源的索引内容。"""

    name: str
    plugins: tuple[RemotePlugin, ...] = field(default_factory=tuple)
    schema: int = INDEX_SCHEMA
    # 源发布者声明（schema 2 可选；未签名源不可信，仅作展示）。
    publisher: str = ""
    # 验签通过后的 key_id — 这是**密码学证明的身份**；None = 未签名 / 未验证。
    signer_key_id: str | None = None

    @classmethod
    def from_bytes(cls, data: bytes, *, require_signature: bool = False) -> PluginIndex:
        """解析索引；任何条目不合法都整体拒绝（fail closed，避免列表缺项误导用户）。

        schema 2（3.0.2）：必须带合法 `signature`，用编译进宿主的公钥验签通过
        才信任其中的 hash。schema 1（3.0.1 兼容）：旧的无签名格式，仅当调用方
        不要求签名时接受 —— `require_signature=True` 时收到 schema 1 视为**降级
        攻击**并拒绝（内置官方源在阶段 B 会固定该标志）。
        """
        if len(data) > MAX_INDEX_BYTES:
            raise RegistryValidationError(f"索引超过 {MAX_INDEX_BYTES} 字节上限")
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RegistryValidationError("索引不是合法 UTF-8 JSON") from exc
        if not isinstance(payload, dict):
            raise RegistryValidationError("索引根节点必须是对象")
        schema = payload.get("schema")
        if schema not in SUPPORTED_SCHEMAS:
            raise RegistryValidationError(
                f"索引 schema 不支持: {schema!r}（支持 {SUPPORTED_SCHEMAS}）"
            )
        signer_key_id: str | None = None
        if schema == 2:
            signature = parse_signature(payload)
            if signature is None:
                raise RegistryValidationError("schema 2 索引必须带 signature 字段")
            try:
                verify_index_signature(data, signature)
            except SignatureError as exc:
                raise RegistryValidationError(f"索引验签失败: {exc}") from exc
            # 验签通过后才记录签名者身份 —— 未通过时整个索引已被拒绝，
            # 不会把攻击者自报的 key_id 传播到 UI。
            signer_key_id = signature["key_id"]
        elif require_signature:
            raise RegistryValidationError(
                "该源要求签名，但收到无签名的 schema 1 索引（疑似降级攻击）"
            )
        raw_plugins = payload.get("plugins", [])
        if not isinstance(raw_plugins, list):
            raise RegistryValidationError("索引 plugins 必须是数组")
        plugins = tuple(RemotePlugin.from_dict(item) for item in raw_plugins)
        ids = [p.id for p in plugins]
        if len(ids) != len(set(ids)):
            raise RegistryValidationError("索引中存在重复插件 id")
        return cls(
            name=str(payload.get("name", "")),
            plugins=plugins,
            schema=schema,
            publisher=str(payload.get("publisher", "")).strip(),
            signer_key_id=signer_key_id,
        )


@dataclass(frozen=True)
class PluginSource:
    """一个已添加的插件源。"""

    name: str
    url: str

    @classmethod
    def from_dict(cls, data: object) -> PluginSource:
        if not isinstance(data, dict):
            raise RegistryValidationError("源条目必须是对象")
        name = str(data.get("name", "")).strip()
        url = str(data.get("url", "")).strip()
        if not name or len(name) > 64 or _BAD_SOURCE_NAME_RE.search(name):
            raise RegistryValidationError(f"源名称不合法: {name!r}")
        if not is_https_url(url):
            raise RegistryValidationError(f"源 URL 必须是 HTTPS: {url!r}")
        return cls(name=name, url=url)

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "url": self.url}

    @property
    def index_url(self) -> str:
        """拼出索引 URL — 保留 URL 已有查询串，只替换 / 追加路径末段。"""
        parts = urlsplit(self.url)
        base = parts.path.rstrip("/")
        path = f"{base}/{DEFAULT_INDEX_NAME}" if base else f"/{DEFAULT_INDEX_NAME}"
        return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


@dataclass(frozen=True)
class InstalledPlugin:
    """一条安装记录（版本 / 来源，用于更新提示）。"""

    id: str
    version: str
    source: str
    artifact_url: str = ""
    sha256: str = ""
    # 来源身份快照 — 删源后仍可追溯「这个插件当初是谁发布的、从哪装的」。
    publisher: str = ""
    source_url: str = ""
    signer_key_id: str | None = None

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "version": self.version,
            "source": self.source,
            "artifact_url": self.artifact_url,
            "sha256": self.sha256,
            "publisher": self.publisher,
            "source_url": self.source_url,
            "signer_key_id": self.signer_key_id or "",
        }


@dataclass(frozen=True)
class SourceFetchResult:
    """单个源的抓取结果 — 失败只记在该源上，不阻断其它源。"""

    source: PluginSource
    plugins: tuple[RemotePlugin, ...] = ()
    error: str | None = None
    # 索引声明的发布者（未验证）+ 验签通过的 key_id（已验证身份）。
    publisher: str = ""
    signer_key_id: str | None = None
    # 本次抓取失败、plugins 来自上次成功快照（P1-2 缓存降级）。
    # True 时 UI 必须显示「暂时不可用·显示旧快照」，不得当作「确实为空」。
    stale: bool = False
    # 成功抓取的索引原始字节，供持久化缓存使用；失败结果为空。
    # 缓存加载时重新走 PluginIndex.from_bytes 验签，篡改缓存同样过不了官方源。
    raw_index: bytes = field(default=b"", repr=False)

    @property
    def verified(self) -> bool:
        """该源索引是否通过宿主内置公钥验签（未签名源为 False）。"""
        return self.signer_key_id is not None


# ---- URL / 读取 ----


def is_official_source(source: PluginSource) -> bool:
    """该源是否指向内置官方源（按 URL 判定，不按名称）。

    只看 URL：源名称是用户可改的展示标签，不能作为信任依据；攻击者起一个叫
    「tgmonitor 官方」的源不应获得强制验签特权。URL 做规范化比较（去尾部斜杠、
    忽略查询串），使 `https://x.cn` 与 `https://x.cn/` 等价。
    """
    candidate = urlsplit(source.url.strip())
    official = urlsplit(OFFICIAL_SOURCE_URL)
    return (
        candidate.scheme.lower() == official.scheme.lower()
        and candidate.netloc.lower() == official.netloc.lower()
        and candidate.path.rstrip("/") == official.path.rstrip("/")
    )


def is_https_url(url: str) -> bool:
    """只接受 HTTPS 且有主机名的 URL — 插件是可信进程内代码，明文 HTTP 直接拒绝。"""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.netloc)


def http_get(url: str, timeout: float, max_bytes: int) -> bytes:
    """读取一个 HTTPS URL 的全部字节，带超时与大小上限。

    模块级函数便于测试 monkeypatch；生产唯一调用方是 `_http_get_async`。
    """
    if not is_https_url(url):
        raise RegistryFetchError(f"拒绝非 HTTPS URL: {url!r}")
    try:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            final_url = resp.geturl()
            # 重定向可能把 https 降级成 http —— 最终 URL 再校验一次。
            if not is_https_url(final_url):
                raise RegistryFetchError(f"重定向到非 HTTPS URL: {final_url!r}")
            data = resp.read(max_bytes + 1)
    except RegistryFetchError:
        raise
    except Exception as exc:
        raise RegistryFetchError(f"下载失败: {exc}") from exc
    if len(data) > max_bytes:
        raise RegistryFetchError(f"下载超过 {max_bytes} 字节上限")
    return data


async def _http_get_async(
    url: str,
    *,
    # urllib 的 float 秒数，不要用 asyncio.timeout 替换。
    timeout: float = FETCH_TIMEOUT,  # noqa: ASYNC109
    max_bytes: int = MAX_ARCHIVE_BYTES,
) -> bytes:
    """把阻塞的 urllib 读取挪到线程，避免卡住事件循环。"""
    return await asyncio.to_thread(http_get, url, timeout, max_bytes)


# ---- sources.json / installed.json ----


def read_sources(plugins_dir: Path) -> tuple[PluginSource, ...]:
    """读源列表；文件损坏 / 条目非法都跳过该条目，不阻断应用。"""
    data = _read_json(plugins_dir / SOURCES_FILE, {})
    if not isinstance(data, dict):
        return ()
    raw = data.get("sources", ())
    if not isinstance(raw, list):
        return ()
    result: list[PluginSource] = []
    seen_names: set[str] = set()
    for item in raw:
        try:
            source = PluginSource.from_dict(item)
        except RegistryValidationError:
            log.warning("插件源条目非法,已忽略: %r", item)
            continue
        if source.name in seen_names:
            continue
        seen_names.add(source.name)
        result.append(source)
    return tuple(result)


def write_sources(plugins_dir: Path, sources: Sequence[PluginSource]) -> None:
    """原子写源列表（名称去重，顺序稳定）。"""
    unique: dict[str, PluginSource] = {s.name: s for s in sources}
    _atomic_write_json(
        plugins_dir / SOURCES_FILE,
        {"sources": [unique[name].to_dict() for name in sorted(unique)]},
    )


def add_source(plugins_dir: Path, name: str, url: str) -> tuple[PluginSource, ...]:
    """添加一个源；同名或同 URL 已存在则幂等返回现有列表。"""
    source = PluginSource.from_dict({"name": name, "url": url})
    sources = list(read_sources(plugins_dir))
    if any(s.name == source.name or s.url == source.url for s in sources):
        return tuple(sources)
    sources.append(source)
    write_sources(plugins_dir, sources)
    return tuple(sources)


def remove_source(plugins_dir: Path, name: str) -> tuple[PluginSource, ...]:
    """按名称删除源；不存在时幂等。"""
    sources = [s for s in read_sources(plugins_dir) if s.name != name]
    write_sources(plugins_dir, sources)
    return tuple(sources)


def read_installed(plugins_dir: Path) -> dict[str, InstalledPlugin]:
    """读安装记录；结构不符回退空 dict。"""
    data = _read_json(plugins_dir / INSTALLED_FILE, {})
    if not isinstance(data, dict):
        return {}
    result: dict[str, InstalledPlugin] = {}
    for key, value in data.items():
        if not isinstance(value, dict) or not SAFE_ID_RE.fullmatch(str(key)):
            continue
        result[str(key)] = InstalledPlugin(
            id=str(key),
            version=str(value.get("version", "")),
            source=str(value.get("source", "")),
            artifact_url=str(value.get("artifact_url", "")),
            sha256=str(value.get("sha256", "")),
            publisher=str(value.get("publisher", "")),
            source_url=str(value.get("source_url", "")),
            signer_key_id=str(value.get("signer_key_id", "")) or None,
        )
    return result


def write_installed(plugins_dir: Path, installed: dict[str, InstalledPlugin]) -> None:
    """原子写安装记录（id 排序，diff 稳定）。"""
    _atomic_write_json(
        plugins_dir / INSTALLED_FILE,
        {pid: installed[pid].to_dict() for pid in sorted(installed)},
    )


# ---- 远端索引缓存（CLI 无状态进程也能列远端插件）----


def read_remote_cache(plugins_dir: Path) -> tuple[SourceFetchResult, ...]:
    """读取上次成功抓取的远端索引快照；损坏 / 验签失败一律跳过该源。

    缓存存索引**原始字节**而非解析结果：加载时复用 `PluginIndex.from_bytes`
    重新验签（官方源强制），篡改缓存文件也伪造不了 `verified` 身份。已删除
    的源不再复活 —— 以当前 `sources.json` 为准。
    """
    payload = _read_json(plugins_dir / REMOTE_CACHE_FILE, {})
    if not isinstance(payload, dict) or payload.get("version") != REMOTE_CACHE_VERSION:
        return ()
    active_names = {source.name for source in read_sources(plugins_dir)}
    results: list[SourceFetchResult] = []
    for item in payload.get("results", ()):
        if not isinstance(item, dict):
            continue
        try:
            source = PluginSource.from_dict(item.get("source"))
            if source.name not in active_names:
                continue
            index_bytes = base64.b64decode(str(item.get("index_b64", "")), validate=True)
            # 与在线抓取同一策略:官方源强制验签、第三方可选。
            index = PluginIndex.from_bytes(
                index_bytes, require_signature=is_official_source(source)
            )
        except Exception as exc:  # noqa: BLE001 - 单条缓存损坏不影响其它源
            log.warning("插件源缓存条目无效,已跳过: %s", exc)
            continue
        raw_error = item.get("error")
        results.append(
            SourceFetchResult(
                source=source,
                plugins=index.plugins,
                publisher=index.publisher,
                signer_key_id=index.signer_key_id,
                raw_index=index_bytes,
                error=raw_error if isinstance(raw_error, str) else None,
                stale=bool(item.get("stale", False)),
            )
        )
    return tuple(results)


def write_remote_cache(plugins_dir: Path, results: Sequence[SourceFetchResult]) -> None:
    """原子写远端索引快照（按源名排序，diff 稳定）。失败源无快照则不落盘。"""
    entries: list[dict[str, Any]] = []
    for result in sorted(results, key=lambda r: r.source.name):
        if not result.raw_index:
            continue
        entries.append(
            {
                "source": {"name": result.source.name, "url": result.source.url},
                "index_b64": base64.b64encode(result.raw_index).decode("ascii"),
                "error": result.error,
                "stale": result.stale,
            }
        )
    _atomic_write_json(
        plugins_dir / REMOTE_CACHE_FILE,
        {"version": REMOTE_CACHE_VERSION, "results": entries},
    )


# ---- 索引抓取 ----


async def fetch_source(
    source: PluginSource,
    *,
    getter: HttpGet | None = None,
    require_signature: bool | None = None,
) -> SourceFetchResult:
    """抓取单个源的索引。失败只落在该结果的 `error` 上，不抛给调用方。

    `require_signature=None`（默认）= **按源自动判定**：内置官方源强制验签，
    第三方源不强制（签名可选、UI 标未验证）。显式传 True/False 仅供测试覆盖；
    生产调用方一律走默认，不能绕过官方源的强制验签。
    """
    if require_signature is None:
        require_signature = is_official_source(source)
    try:
        if getter is None:
            data = await _http_get_async(source.index_url, max_bytes=MAX_INDEX_BYTES)
        else:
            data = await asyncio.to_thread(getter, source.index_url, FETCH_TIMEOUT, MAX_INDEX_BYTES)
        index = PluginIndex.from_bytes(data, require_signature=require_signature)
    except Exception as exc:  # noqa: BLE001 - 单个源的任意失败都必须降级，不阻断其它源
        log.warning("插件源 %s 索引抓取失败: %s", source.name, exc)
        return SourceFetchResult(source=source, error=str(exc))
    return SourceFetchResult(
        source=source,
        plugins=index.plugins,
        publisher=index.publisher,
        signer_key_id=index.signer_key_id,
        raw_index=data,
    )


async def fetch_all_sources(
    plugins_dir: Path, *, getter: HttpGet | None = None, require_signature: bool | None = None
) -> tuple[SourceFetchResult, ...]:
    """串行抓取全部源（源数量小，串行避免对目标站点的并发冲击）。"""
    results: list[SourceFetchResult] = []
    for source in read_sources(plugins_dir):
        results.append(
            await fetch_source(source, getter=getter, require_signature=require_signature)
        )
    return tuple(results)


def merge_fetch_results(
    fresh: Sequence[SourceFetchResult], previous: Sequence[SourceFetchResult]
) -> tuple[SourceFetchResult, ...]:
    """把本次抓取结果与上次成功快照合并（P1-2 缓存降级）。

    - 抓取成功的源 → 用新结果替换（快照随之刷新）；
    - 抓取失败的源 → 若上次有**成功且非空**的快照，保留它并挂上本次 error、
      标 `stale=True`；否则保留失败结果（空 plugins + error），不伪造旧数据；
    - 上次快照里有、但本次 sources.json 已删除的源 → 不复活（以当前源清单为准）。

    纯函数、无 IO / 无 Qt，便于隔离单测。
    """
    old_by_name = {r.source.name: r for r in previous if r.error is None and r.plugins}
    merged: list[SourceFetchResult] = []
    for result in fresh:
        if result.error is None:
            merged.append(result)
            continue
        old = old_by_name.get(result.source.name)
        if old is None:
            merged.append(result)
            continue
        # 保留旧快照的 plugins / 身份 / URL，只挂本次 error 并标 stale。
        merged.append(replace(old, error=result.error, stale=True))
    return tuple(merged)


# ---- 包校验与安装 ----


def _verify_archive(data: bytes, artifact: Artifact) -> None:
    """SHA256 校验 — 强制项，缺失或不匹配一律拒绝安装。"""
    # SHA256 是权威校验，先于 size 报告 —— size 只是索引里的元数据提示，
    # 内容变了但长度碰巧相同的攻击也要靠哈希才能拦住。
    digest = hashlib.sha256(data).hexdigest()
    if not hmac.compare_digest(digest, artifact.sha256):
        raise RegistryValidationError("包 SHA256 校验失败")
    if artifact.size and len(data) != artifact.size:
        raise RegistryValidationError(
            f"包大小不符: 期望 {artifact.size} 字节, 实际 {len(data)} 字节"
        )


def _safe_member_name(name: str) -> str:
    """校验 zip 成员名，返回归一化相对路径；任何越界尝试都拒绝。"""
    if not name or name.startswith("/") or "\\" in name:
        raise RegistryValidationError(f"非法的 zip 成员路径: {name!r}")
    parts = Path(name).parts
    if ".." in parts or any(p.startswith("/") for p in parts):
        raise RegistryValidationError(f"zip 成员越界: {name!r}")
    normalized = Path(*parts)
    if normalized == Path("."):
        raise RegistryValidationError(f"zip 成员为空路径: {name!r}")
    return normalized.as_posix()


def _inspect_zip_entries(
    infos: list[zipfile.ZipInfo],
) -> tuple[dict[str, zipfile.ZipInfo], str]:
    """校验全部 zip 条目并返回（相对路径 → 条目）+ 包裹目录前缀。"""
    if len(infos) > MAX_ENTRIES:
        raise RegistryValidationError(f"zip 条目过多: {len(infos)} > {MAX_ENTRIES}")
    if sum(info.file_size for info in infos) > MAX_TOTAL_UNCOMPRESSED:
        raise RegistryValidationError(f"zip 解压总量超过 {MAX_TOTAL_UNCOMPRESSED} 字节")

    entries: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        if info.is_dir():
            continue
        rel = _safe_member_name(info.filename)
        # Unix 模式高 16 位含文件类型；0o120000 = 符号链接。
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise RegistryValidationError(f"zip 含符号链接,拒绝: {info.filename!r}")
        if info.file_size > MAX_ARCHIVE_BYTES:
            raise RegistryValidationError(f"zip 单文件超过 {MAX_ARCHIVE_BYTES} 字节")
        entries[rel] = info

    if {"plugin.py", "plugin.toml"} <= set(entries):
        return entries, ""
    # 单层包裹目录（GitHub 打包常见）：<name>/plugin.py + <name>/plugin.toml。
    for candidate in {name.split("/", 1)[0] for name in entries}:
        if {f"{candidate}/plugin.py", f"{candidate}/plugin.toml"} <= set(entries):
            return entries, f"{candidate}/"
    raise RegistryValidationError("zip 必须包含 plugin.py 与 plugin.toml")


def _extract_archive(data: bytes, dest: Path, plugin_id: str) -> None:
    """安全解压到 staging 目录：拒绝绝对路径 / `..` / 符号链接 / 超大文件。

    接受两种包布局：
    - 平铺：zip 根直接含 `plugin.py` + `plugin.toml`；
    - 单层包裹目录：`<id>/plugin.py` + `<id>/plugin.toml`（GitHub 打包常见）。
    其它嵌套层级拒绝 —— 插件就是两个文件，没必要放更深的目录。
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            entries, prefix = _inspect_zip_entries(zf.infolist())
            for rel, info in entries.items():
                if prefix and not rel.startswith(prefix):
                    continue
                target_rel = rel[len(prefix) :] if prefix else rel
                target = dest / target_rel
                # 二次防御：绝对化后仍必须落在 dest 内。
                if not target.resolve().is_relative_to(dest.resolve()):
                    raise RegistryValidationError(f"zip 成员越界: {info.filename!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, target.open("wb") as out:
                    shutil.copyfileobj(src, out, length=1024 * 1024)
    except RegistryValidationError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise InstallError(f"zip 解压失败: {exc}") from exc
    del plugin_id  # 预留：将来校验包裹目录名与 id 一致


def _validate_staged_manifest(staging: Path, remote: RemotePlugin) -> None:
    """校验包内 manifest 与索引声明一致 — 防止「装 A 得到 B」。"""
    manifest_path = staging / "plugin.toml"
    try:
        with manifest_path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, ValueError) as exc:
        raise RegistryValidationError(f"包内 plugin.toml 解析失败: {exc}") from exc
    try:
        manifest = PluginManifest.from_dict(data)
    except ValueError as exc:
        raise RegistryValidationError(f"包内 manifest 非法: {exc}") from exc
    if manifest.id != remote.id:
        raise RegistryValidationError(
            f"包内 manifest.id={manifest.id!r} 与索引 id={remote.id!r} 不符"
        )
    if not manifest.is_compatible(PLUGIN_API_VERSION):
        raise RegistryValidationError(
            f"插件 {remote.id} 需要插件 API >= {manifest.min_app_version}, "
            f"当前 {PLUGIN_API_VERSION}"
        )


# 支持的索引条目最低宿主版本也用同一门禁 —— 索引声明过于超前时直接拒绝。
def _check_remote_compatibility(remote: RemotePlugin, *, api_version: str) -> None:
    if parse_version(api_version) < parse_version(remote.min_app_version):
        raise RegistryValidationError(
            f"插件 {remote.id} 声明需要宿主 >= {remote.min_app_version}, 当前 {api_version}"
        )


async def install_plugin(
    plugins_dir: Path,
    remote: RemotePlugin,
    source_name: str,
    *,
    api_version: str = PLUGIN_API_VERSION,
    getter: HttpGet | None = None,
    source_url: str = "",
    signer_key_id: str | None = None,
) -> Path:
    """下载 → 校验 → 安全解压 → 原子替换 → 写安装记录。

    失败时清理 staging，已安装目录保持原样（回滚）；抛 `RegistryError` 子类。
    成功返回安装目录，调用方再 `host.refresh_discovered()` 让插件进入发现表。
    """
    if not SAFE_ID_RE.fullmatch(remote.id):
        raise RegistryValidationError(f"插件 id 不安全: {remote.id!r}")
    _check_remote_compatibility(remote, api_version=api_version)

    if getter is None:
        data = await _http_get_async(remote.artifact.url)
    else:
        data = await asyncio.to_thread(
            getter, remote.artifact.url, FETCH_TIMEOUT, MAX_ARCHIVE_BYTES
        )
    _verify_archive(data, remote.artifact)

    # 落盘（解压 / 原子替换 / 写记录）全在线程里做：
    # zip 解压是 CPU+IO 混合且可能到 50MB，阻塞 GUI 的 qasync 主循环会卡 UI。
    target = await asyncio.to_thread(
        _install_bytes,
        plugins_dir,
        data,
        remote,
        source_name,
        source_url=source_url,
        signer_key_id=signer_key_id,
    )
    return target


def _install_bytes(
    plugins_dir: Path,
    data: bytes,
    remote: RemotePlugin,
    source_name: str,
    *,
    source_url: str = "",
    signer_key_id: str | None = None,
) -> Path:
    """同步落盘：安全解压 → 原子替换 → 写安装记录（失败回滚）。"""
    plugins_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".install-{remote.id}-", dir=str(plugins_dir)))
    backup: Path | None = None
    target = plugins_dir / remote.id
    try:
        _extract_archive(data, staging, remote.id)
        _validate_staged_manifest(staging, remote)
        if target.exists():
            backup = plugins_dir / f".backup-{remote.id}-{staging.name[-8:]}"
            target.rename(backup)
        staging.rename(target)
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
            backup = None
    except Exception:
        # 替换中途失败：把旧目录换回来，删掉 staging / 残留 backup。
        if backup is not None and backup.exists() and not target.exists():
            try:
                backup.rename(target)
            except OSError:
                log.exception("插件 %s 安装回滚失败,旧版本在 %s", remote.id, backup)
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise

    installed = read_installed(plugins_dir)
    installed[remote.id] = InstalledPlugin(
        id=remote.id,
        version=remote.version,
        source=source_name,
        artifact_url=remote.artifact.url,
        sha256=remote.artifact.sha256,
        publisher=remote.publisher,
        source_url=source_url,
        signer_key_id=signer_key_id,
    )
    write_installed(plugins_dir, installed)
    return target


def uninstall_plugin(plugins_dir: Path, plugin_id: str) -> bool:
    """删除一个已安装插件目录 + 安装记录。

    **调用方必须先 `host.disable(plugin_id)`**（停任务 / 退订 / 注销能力），
    本函数只做文件层删除。返回是否真的删掉了目录。路径严格限定在
    `plugins_dir/<safe-id>`，绝不递归其它目录。
    """
    if not SAFE_ID_RE.fullmatch(plugin_id):
        raise InstallError(f"插件 id 不安全: {plugin_id!r}")
    target = plugins_dir / plugin_id
    if not target.is_dir():
        return False
    if not target.resolve().is_relative_to(plugins_dir.resolve()):
        raise InstallError(f"插件目录越界: {target}")
    shutil.rmtree(target)
    installed = read_installed(plugins_dir)
    if plugin_id in installed:
        del installed[plugin_id]
        write_installed(plugins_dir, installed)
    return True


def _all_remote_matches(
    results: Sequence[SourceFetchResult], plugin_id: str
) -> tuple[tuple[PluginSource, RemotePlugin], ...]:
    """按 id 收集所有源的声明（不判冲突，供精确查找 / 冲突汇总复用）。"""
    return tuple(
        (result.source, plugin)
        for result in results
        for plugin in result.plugins
        if plugin.id == plugin_id
    )


def find_remote(
    results: Sequence[SourceFetchResult], plugin_id: str
) -> tuple[PluginSource, RemotePlugin] | None:
    """按 id 找插件；**多源同 id 一律抛 `RegistryConflictError`**，不再静默取先者。

    这是抢注 / 投毒的关键闸门：攻击者把自己的源排在官方源前面，旧实现会无声
    装到恶意包。调用方要解析同 id 条目，必须改用 `find_remote_in` 显式指定源。
    """
    matches = _all_remote_matches(results, plugin_id)
    if not matches:
        return None
    if len(matches) > 1:
        raise RegistryConflictError(plugin_id, tuple(s.name for s, _ in matches))
    return matches[0]


def find_remote_in(
    results: Sequence[SourceFetchResult], plugin_id: str, source_name: str
) -> tuple[PluginSource, RemotePlugin] | None:
    """在**指定源**里按 id 找插件 — 用户已显式选源时走这里，跳过冲突判定。

    只在源名精确匹配时返回；同名源在 `read_sources` 已去重，不会歧义。
    """
    for source, plugin in _all_remote_matches(results, plugin_id):
        if source.name == source_name:
            return source, plugin
    return None


def source_conflicts(results: Sequence[SourceFetchResult]) -> dict[str, tuple[str, ...]]:
    """汇总多源同 id 的冲突：`{plugin_id: (源名, ...)}`，供 UI / CLI 提示选源。"""
    by_id: dict[str, list[str]] = {}
    for result in results:
        for plugin in result.plugins:
            names = by_id.setdefault(plugin.id, [])
            if result.source.name not in names:
                names.append(result.source.name)
    return {pid: tuple(names) for pid, names in by_id.items() if len(names) > 1}


def update_available(installed: InstalledPlugin, remote: RemotePlugin) -> bool:
    """远程版本是否比已安装版本新（朴素三段式比较，与 manifest 同规则）。"""
    return parse_version(remote.version) > parse_version(installed.version)


def index_to_dict(index: PluginIndex) -> dict[str, Any]:
    """给 CLI --json / UI 呈现用的轻量 dict。"""
    return {
        "name": index.name,
        "schema": index.schema,
        "publisher": index.publisher,
        "signer_key_id": index.signer_key_id,
        "plugins": [
            {
                "id": p.id,
                "publisher": p.publisher,
                "name": p.name,
                "version": p.version,
                "description": p.description,
                "min_app_version": p.min_app_version,
                "capabilities": list(p.capabilities),
                "size": p.artifact.size,
            }
            for p in index.plugins
        ],
    }
