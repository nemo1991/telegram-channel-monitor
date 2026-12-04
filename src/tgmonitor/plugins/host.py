"""插件宿主 — 状态机 + 进程级单例 + 生命周期钩子。

`PluginHost` 可独立实例化(测试友好),`PLUGIN_HOST` 是进程级单例
(复用 `core.export.base.EXPORTERS` 的既有范式)。宿主不进入 `AppService`
的公开表面 — 它由 `core.runtime.bootstrap()` 在装配完成后激活,
在 `shutdown()` 里先于 backend 关闭而停用。

**失败隔离**:单个插件的发现 / 实例化 / `activate` 任一阶段抛异常,
都只标记该插件 FAILED 并记日志,不向上抛、不阻断启动。这与
objectstore.connect 的降级策略一致。

**发现 ≠ 启用**:manifest 只登记,只有 `enabled.json` 显式列出的 id 才激活。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from tgmonitor.core.config import _user_data_dir
from tgmonitor.core.events import EventBus
from tgmonitor.core.export.base import EXPORTERS
from tgmonitor.plugins.api import (
    EventBusView,
    Plugin,
    PluginContext,
    SettingsView,
    UiContribution,
    _DelegatingPluginApi,
)
from tgmonitor.plugins.config import (
    PluginConfig,
    read_all_config,
    read_enabled,
    write_all_config,
    write_enabled,
)
from tgmonitor.plugins.loader import DiscoveredPlugin, discover_all
from tgmonitor.plugins.manifest import PLUGIN_API_VERSION, PluginManifest
from tgmonitor.plugins.registry import (
    PluginSource,
    RegistryConflictError,
    RegistryError,
    RemotePlugin,
    SourceFetchResult,
    fetch_all_sources,
    find_remote,
    find_remote_in,
    install_plugin,
    merge_fetch_results,
    read_installed,
    read_remote_cache,
    read_sources,
    source_conflicts,
    uninstall_plugin,
    update_available,
    write_remote_cache,
)
from tgmonitor.plugins.schedule import JobSnapshot, SchedulerView, TaskTable

log = logging.getLogger(__name__)

# PLUGIN_API_VERSION 单一真源在 manifest.py，这里 re-export 兼容既有
# `from tgmonitor.plugins.host import PLUGIN_API_VERSION` 的调用方（含测试）。


class PluginState(str, Enum):
    """插件生命周期状态。"""

    DISCOVERED = "discovered"  # 已发现,但未启用 / 版本不兼容
    ACTIVE = "active"
    FAILED = "failed"  # 激活失败,已隔离
    DISABLED = "disabled"  # 显式停用(发现过但未在 enabled.json)


@dataclass
class PluginRecord:
    """单个插件的运行时记录 — 诊断 / UI 插件管理页读取。"""

    manifest: PluginManifest
    state: PluginState
    source: str
    error: str | None = None
    plugin: Plugin | None = field(default=None, repr=False)
    context: PluginContext | None = field(default=None, repr=False)
    # 本插件注册的导出格式 key — host 记账,deactivate 时逐个 unregister。
    export_formats: tuple[str, ...] = ()
    # UI 页面贡献(阶段 4)— 只含数据 + factory,不含 QWidget/QIcon。
    ui_contribution: UiContribution | None = None


class PluginHost:
    """插件宿主:发现 → 门禁 → 激活 → 停用。可独立实例化供测试。"""

    def __init__(
        self,
        plugins_dir: Path | None = None,
        *,
        api_version: str = PLUGIN_API_VERSION,
    ) -> None:
        self._plugins_dir = plugins_dir or (_user_data_dir() / "plugins")
        self._api_version = api_version
        self._records: dict[str, PluginRecord] = {}
        self._activated = False
        # 运行期钩子状态 — 与 _activated(装配期)分离。start_all/stop_all 幂等,
        # 由 AppService.start/shutdown + pause/resume 驱动,可反复切换。
        self._running = False
        # 阶段 4 插件管理页:发现缓存 + 激活依赖快照 + 状态订阅。
        # 热 enable 需要重建 PluginContext(bus / 域服务 / settings),这些在
        # bootstrap 时才有;activate_all 成功后留快照,运行期 enable 复用。
        self._discovered: dict[str, DiscoveredPlugin] = {}
        self._bus: EventBus | None = None
        self._app_services: dict[str, Any] = {}
        self._settings_view: SettingsView | None = None
        self._state_listeners: list[Callable[[], None]] = []
        # schedule 能力:宿主统一任务表(按 plugin_id 分区),插件只经 SchedulerView
        # 登记;Task 的物化 / 取消 / 回收都收在这里,不让插件起野任务。
        self._tasks = TaskTable()
        # 3.0.1 插件源:最近一次抓取的远端目录缓存。UI / CLI 读它展示可安装
        # 插件;网络失败保留上次成功结果(降级展示,不让列表凭空消失)。
        # 缓存落在 <plugins_dir>/remote_cache.json —— CLI 每子命令独立进程,
        # 不持久化则 `plugin remote` 永远为空。加载时重新验签,fail closed。
        self._remote_results: tuple[SourceFetchResult, ...] = read_remote_cache(self._plugins_dir)

    @property
    def plugins_dir(self) -> Path:
        return self._plugins_dir

    def records(self) -> Mapping[str, PluginRecord]:
        """只读记录快照 — UI 管理页 / 诊断用。"""
        return MappingProxyType(dict(self._records))

    def activate_all(
        self,
        bus: EventBus,
        *,
        app_services: Mapping[str, Any],
        settings: Any,
    ) -> list[PluginRecord]:
        """发现并激活所有已启用插件。

        `app_services` 是 `{"messages": ..., "media": ..., "channels": ...}`
        的域服务映射 — 由调用方(runtime)传入,host 不直接依赖 AppService,
        避免形成新的 god 依赖。返回值是本轮被激活的记录列表(诊断用)。
        """
        if self._activated:
            log.debug("PluginHost 已激活,跳过重复 activate_all")
            return []
        self._activated = True

        discovered = discover_all(self._plugins_dir)
        self._discovered = {item.manifest.id: item for item in discovered}
        # 留激活依赖快照 —— 运行期 enable 要用同一 bus / 域服务 / settings
        # 重建 PluginContext,不能让热启用拿到一个空门面。
        self._bus = bus
        self._app_services = dict(app_services)
        self._settings_view = SettingsView.from_settings(settings)

        enabled = read_enabled(self._plugins_dir)
        activated: list[PluginRecord] = []

        for item in discovered:
            pid = item.manifest.id
            if pid not in enabled:
                self._records[pid] = PluginRecord(
                    manifest=item.manifest, state=PluginState.DISABLED, source=item.source
                )
                continue
            rec = self._activate_one(item)
            self._records[pid] = rec
            if rec.state is PluginState.ACTIVE:
                activated.append(rec)
        return activated

    def _activate_one(self, item: DiscoveredPlugin) -> PluginRecord:
        """激活单个插件 — activate_all 与热 enable 共用的唯一激活路径。

        版本门禁 / 未知能力警告 / activate / exporter 注册 / ui 贡献读取都
        收在这里,保证启动激活与运行期热启用行为完全一致。失败返回 FAILED
        记录(不写 `_records`,由调用方决定何时落账)。
        """
        pid = item.manifest.id
        if not item.manifest.is_compatible(self._api_version):
            log.warning("插件 %s 版本不兼容,跳过", pid)
            return PluginRecord(
                manifest=item.manifest,
                state=PluginState.FAILED,
                source=item.source,
                error=(
                    f"需要插件 API >= {item.manifest.min_app_version}, 当前 {self._api_version}"
                ),
            )
        for cap in item.manifest.unknown_capabilities():
            log.warning("插件 %s 声明了未知能力 %s,宿主将忽略", pid, cap)

        assert self._bus is not None and self._settings_view is not None
        ctx = self._build_context(item, self._bus, self._app_services, self._settings_view)
        # exporter 注册在 ui 读取之前 —— 两者之间失败时必须回滚已注册格式,
        # 否则会留下「插件 FAILED 但导出格式还活着」的幽灵能力。
        export_formats: tuple[str, ...] = ()
        try:
            plugin = item.factory()
            plugin.activate(ctx)
            # export 能力:activate 成功后才注册 —— 插件可能按 config
            # 决定提供哪些格式,且激活失败时不应留下残留格式。
            export_formats = self._register_exporters(plugin, item.manifest)
            # ui 能力:activate 成功后才读贡献 —— 插件可能按 config 决定
            # 是否贡献页面。只取数据 + factory,不构造任何 Qt 对象。
            ui_contribution = self._read_ui_contribution(plugin, item.manifest)
        except Exception as exc:
            log.exception("插件 %s activate 失败,已隔离", pid)
            for fmt in export_formats:
                try:
                    EXPORTERS.unregister(fmt)
                except Exception:
                    log.exception("插件 %s 回滚导出格式 %s 失败", pid, fmt)
            # 激活中途可能已登记定时任务 / 订阅,失败时必须一起回滚 —— 否则
            # 插件 FAILED 但任务仍在跑(与 exporter 幽灵残留同一类 bug)。
            self._tasks.drop_plugin(pid)
            ctx.deactivate_hooks()
            return PluginRecord(
                manifest=item.manifest,
                state=PluginState.FAILED,
                source=item.source,
                error=str(exc),
            )
        return PluginRecord(
            manifest=item.manifest,
            state=PluginState.ACTIVE,
            source=item.source,
            plugin=plugin,
            context=ctx,
            export_formats=export_formats,
            ui_contribution=ui_contribution,
        )

    def _register_exporters(self, plugin: Plugin, manifest: PluginManifest) -> tuple[str, ...]:
        """把插件声明的 exporter 注册到全局注册表,返回注册到的 format key。

        失败时回滚已注册的格式再上抛 —— 由 `activate_all` 的 except 收口
        将该插件标记 FAILED。注册原语在 registry,生命周期驱动在 host。
        """
        if "export" not in manifest.capabilities:
            return ()
        providers = getattr(plugin, "exporters", ())
        if not providers:
            log.warning("插件 %s 声明 export 能力但未提供 exporters", manifest.id)
            return ()
        registered: list[str] = []
        try:
            for provider in providers:
                instance = provider() if isinstance(provider, type) else provider
                registered.append(EXPORTERS.register(instance))
        except Exception:
            for fmt in registered:
                EXPORTERS.unregister(fmt)
            raise
        log.info("插件 %s 注册导出格式: %s", manifest.id, registered)
        return tuple(registered)

    def _read_ui_contribution(
        self, plugin: Plugin, manifest: PluginManifest
    ) -> UiContribution | None:
        """读插件声明的 UI 页面贡献(不做任何 Qt 构造)。

        只在 manifest 声明 ui 能力时读;属性缺失 / 返回 None(插件按配置决定
        不贡献)都返回 None。属性 getter 抛错向上抛 —— 由 `activate_all` 的
        except 收口把插件标记 FAILED(与 exporter 注册失败同策略)。
        """
        if "ui" not in manifest.capabilities:
            return None
        raw = getattr(plugin, "ui_contribution", None)
        if raw is None:
            return None
        if not isinstance(raw, UiContribution):
            log.warning("插件 %s 的 ui_contribution 类型不符,忽略", manifest.id)
            return None
        return raw

    def _build_context(
        self,
        item: DiscoveredPlugin,
        bus: EventBus,
        app_services: Mapping[str, Any],
        settings_view: SettingsView,
    ) -> PluginContext:
        """为每个插件构造独立上下文 — 订阅 / 任务记账都按插件 id 隔离。"""
        pid = item.manifest.id
        return PluginContext(
            bus=EventBusView(bus, owner=pid),
            api=_DelegatingPluginApi(app_services),
            config=PluginConfig(self._plugins_dir, pid),
            scheduler=SchedulerView(
                self._tasks,
                pid,
                item.manifest,
                lambda: self._is_plugin_running(pid),
            ),
            settings=settings_view,
            manifest=item.manifest,
        )

    def _is_plugin_running(self, plugin_id: str) -> bool:
        """该插件是否处于运行期 — 决定运行期登记的任务是否需要立即物化。"""
        rec = self._records.get(plugin_id)
        return self._running and rec is not None and rec.state is PluginState.ACTIVE

    def start_all(self) -> None:
        """会话就绪后启动全部 ACTIVE 插件的运行期钩子。幂等、失败隔离。

        只对已 `activate` 成功(ACTIVE)的插件调可选 `start()`;未实现该钩子的
        老插件视为 no-op。重复调用只生效一次(`_running` 守卫)—— 对应
        app.start() 与 resume_monitor() 可能都走到「就绪」的场景。
        单个插件 start 抛异常只记日志,不影响其它插件,也不改它的 ACTIVE 态
        (启动失败可由插件自己在日志里定位,宿主不做半启动回滚)。
        """
        if not self._activated or self._running:
            return
        self._running = True
        for pid, rec in self._records.items():
            if rec.state is not PluginState.ACTIVE or rec.plugin is None:
                continue
            hook = getattr(rec.plugin, "start", None)
            if hook is not None:
                try:
                    hook()
                except Exception:
                    log.exception("插件 %s start 失败,已隔离", pid)
            # 定时任务物化不依赖可选 start 钩子 —— 只写 activate 的插件也能
            # 用 schedule;任务异常在 TaskTable 内隔离,这里不会被拖垮。
            self._tasks.start_plugin(pid)

    def stop_all(self) -> None:
        """停止全部插件的运行期钩子。幂等、失败隔离。

        只作用于曾成功 `start_all` 的插件(`_running` 守卫),未 start 时 no-op。
        单个插件 stop 抛异常只记日志,保证 pause / shutdown 总能走完。
        """
        if not self._running:
            return
        self._running = False
        for pid, rec in self._records.items():
            if rec.state is not PluginState.ACTIVE or rec.plugin is None:
                continue
            # 先取消任务再调插件 stop:插件 stop 返回时,它的任务已不会再触发。
            self._tasks.stop_plugin(pid)
            hook = getattr(rec.plugin, "stop", None)
            if hook is not None:
                try:
                    hook()
                except Exception:
                    log.exception("插件 %s stop 失败", pid)

    def deactivate_all(self) -> None:
        """停用全部插件:注销导出格式 → 退订事件 → 调插件 deactivate。幂等。

        失败只记日志不抛,保证 shutdown 总能走完(与 runtime.shutdown 策略一致)。
        进入装配期拆除前先 `stop_all()` —— shutdown 路径可能没经过 AppService
        (如测试直接调 runtime.shutdown),确保运行期钩子先停下再撤上下文。
        """
        self.stop_all()
        for pid, rec in self._records.items():
            # 撤上下文前先移除任务登记 —— deactivate 后插件不该再被重启。
            self._tasks.drop_plugin(pid)
            for fmt in rec.export_formats:
                try:
                    EXPORTERS.unregister(fmt)
                except Exception:
                    log.exception("插件 %s 注销导出格式 %s 失败", pid, fmt)
            if rec.context is not None:
                rec.context.deactivate_hooks()
            if rec.plugin is not None:
                try:
                    rec.plugin.deactivate()
                except Exception:
                    log.exception("插件 %s deactivate 失败", pid)
        self._activated = False

    # ------------------------------------------------------------------
    # 热切换 API(阶段 4 插件管理页)
    # ------------------------------------------------------------------

    def subscribe_state(self, listener: Callable[[], None]) -> Callable[[], None]:
        """订阅插件状态变更 — UI 管理页据此刷新列表/导航页。

        返回退订函数(幂等),供 widget 析构时解绑,避免单例持有已销毁视图。
        通知失败只记日志,不影响 enable/disable 主流程。
        """
        if listener not in self._state_listeners:
            self._state_listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._state_listeners:
                self._state_listeners.remove(listener)

        return unsubscribe

    def _notify_state(self) -> None:
        for listener in list(self._state_listeners):
            try:
                listener()
            except Exception:
                log.exception("插件状态变更通知失败,已隔离")

    def refresh_discovered(self) -> tuple[str, ...]:
        """重跑双通道发现,把新出现的插件登记进记录表。

        只登记新插件为 DISABLED(默认安全),**不改动已有插件的状态**——
        否则热切换后的 ACTIVE/DISABLED 会被发现流程冲掉。已卸载插件的旧
        记录保留(状态仍是 DISABLED/FAILED),避免误删用户配置命名空间;
        `enable` 时会对不在 `_discovered` 的 id 拒绝。返回新发现的 id。
        """
        found = discover_all(self._plugins_dir)
        self._discovered = {item.manifest.id: item for item in found}
        fresh: list[str] = []
        for pid, item in self._discovered.items():
            if pid not in self._records:
                self._records[pid] = PluginRecord(
                    manifest=item.manifest, state=PluginState.DISABLED, source=item.source
                )
                fresh.append(pid)
        if fresh:
            self._notify_state()
        return tuple(fresh)

    def enable(self, plugin_id: str) -> bool:
        """热启用一个已发现插件 — 即时生效,无需重启。

        与 `activate_all` 走同一条 `_activate_one` 路径:版本门禁 / activate /
        exporter 注册 / ui 贡献读取完全一致。成功后:
        - 写 `enabled.json`(持久化启用意图,重启仍生效);
        - 若宿主已处于运行期(`_running`)则立即调该插件 `start()`;
        - 通知状态订阅者刷新 UI。
        失败返回 False 并标 FAILED,不改其它插件。重复启用 ACTIVE 插件幂等。
        """
        if plugin_id not in self._discovered:
            log.warning("插件 %s 未发现,无法启用", plugin_id)
            return False
        rec = self._records.get(plugin_id)
        if rec is not None and rec.state is PluginState.ACTIVE:
            return True

        activated = self._activate_one(self._discovered[plugin_id])
        self._records[plugin_id] = activated
        if activated.state is not PluginState.ACTIVE:
            self._notify_state()
            return False

        try:
            write_enabled(
                self._plugins_dir,
                frozenset(set(read_enabled(self._plugins_dir)) | {plugin_id}),
            )
        except Exception:
            log.exception("插件 %s 启用清单写盘失败", plugin_id)

        if self._running:
            if activated.plugin is not None:
                hook = getattr(activated.plugin, "start", None)
                if hook is not None:
                    try:
                        hook()
                    except Exception:
                        log.exception("插件 %s 热启用 start 失败,已隔离", plugin_id)
            self._tasks.start_plugin(plugin_id)
        self._notify_state()
        return True

    def disable(self, plugin_id: str) -> bool:
        """热停用插件 — 即时撤销能力,无需重启。

        顺序:start() 的逆操作 → 注销 exporter → 退订事件 → deactivate()
        → 从 `enabled.json` 移除 → 标 DISABLED → 通知 UI。每步失败只记日志,
        保证停用总能走完(与 deactivate_all 同策略)。重复停用幂等。
        """
        rec = self._records.get(plugin_id)
        if rec is None or rec.state is PluginState.DISABLED:
            return True

        if self._running:
            self._tasks.stop_plugin(plugin_id)
            if rec.plugin is not None:
                hook = getattr(rec.plugin, "stop", None)
                if hook is not None:
                    try:
                        hook()
                    except Exception:
                        log.exception("插件 %s 热停用 stop 失败,已隔离", plugin_id)
        self._tasks.drop_plugin(plugin_id)
        for fmt in rec.export_formats:
            try:
                EXPORTERS.unregister(fmt)
            except Exception:
                log.exception("插件 %s 注销导出格式 %s 失败", plugin_id, fmt)
        if rec.context is not None:
            rec.context.deactivate_hooks()
        if rec.plugin is not None:
            try:
                rec.plugin.deactivate()
            except Exception:
                log.exception("插件 %s deactivate 失败", plugin_id)

        try:
            write_enabled(
                self._plugins_dir,
                frozenset(set(read_enabled(self._plugins_dir)) - {plugin_id}),
            )
        except Exception:
            log.exception("插件 %s 启用清单写盘失败", plugin_id)

        self._records[plugin_id] = PluginRecord(
            manifest=rec.manifest, state=PluginState.DISABLED, source=rec.source
        )
        self._notify_state()
        return True

    def config_for(self, plugin_id: str) -> dict[str, Any]:
        """读某插件配置命名空间 — UI 管理页读值用。"""
        return read_all_config(self._plugins_dir).get(plugin_id, {})

    def save_config(self, plugin_id: str, data: dict[str, Any]) -> None:
        """覆盖写某插件配置命名空间 — 只动自己 id 下的子树,其它插件不变。

        KV 表格的 JSON 字面量解析在 UI 层完成(保留数字/布尔/数组类型),
        宿主只负责原子写盘。写失败上抛,由对话框给用户提示。
        """
        all_config = read_all_config(self._plugins_dir)
        all_config[plugin_id] = data
        write_all_config(self._plugins_dir, all_config)

    # ------------------------------------------------------------------
    # 插件源与远程安装(3.0.1)
    # ------------------------------------------------------------------

    def sources(self) -> tuple[tuple[str, str], ...]:
        """已添加的源 `(name, url)` 快照 — UI / CLI 只读。"""
        return tuple((s.name, s.url) for s in read_sources(self._plugins_dir))

    def add_source(self, name: str, url: str) -> tuple[tuple[str, str], ...]:
        """添加一个源;非法 URL / 名称抛 `RegistryValidationError`。同名幂等。"""
        from tgmonitor.plugins.registry import add_source as _add

        sources = _add(self._plugins_dir, name, url)
        self._notify_state()
        return tuple((s.name, s.url) for s in sources)

    def remove_source(self, name: str) -> tuple[tuple[str, str], ...]:
        """删除源;不影响已安装插件(已下载到本地就是本地插件)。"""
        from tgmonitor.plugins.registry import remove_source as _remove

        sources = _remove(self._plugins_dir, name)
        self._notify_state()
        return tuple((s.name, s.url) for s in sources)

    def remote_results(self) -> tuple[SourceFetchResult, ...]:
        """最近一次抓取的远端目录快照 — 未抓取过时为空元组。"""
        return self._remote_results

    async def fetch_remote(self, *, getter=None) -> tuple[SourceFetchResult, ...]:
        """抓取所有源的索引并合并进缓存（P1-2 缓存降级）。

        单个源失败只记在该源的 `error`,不抛、不阻断其它源。合并规则见
        `merge_fetch_results`：成功的源刷新快照，失败的源保留上次成功快照
        并标 `stale=True`（UI 显示「暂时不可用」而非「确实为空」）。
        已安装插件完全不因抓取失败受影响。
        """
        fresh = await fetch_all_sources(self._plugins_dir, getter=getter)
        self._remote_results = merge_fetch_results(fresh, self._remote_results)
        # 写盘失败不能让本次成功抓取变失败（与 enabled/config 同策略）。
        try:
            write_remote_cache(self._plugins_dir, self._remote_results)
        except Exception:
            log.exception("插件源缓存写盘失败,本次结果仍可用")
        self._notify_state()
        return self._remote_results

    def installed_versions(self) -> dict[str, str]:
        """`{plugin_id: version}` — 已安装插件的版本(用于更新提示)。"""
        return {pid: rec.version for pid, rec in read_installed(self._plugins_dir).items()}

    def source_conflicts(self) -> dict[str, tuple[str, ...]]:
        """远端目录中多源同 id 的冲突 — UI / CLI 据此提示「必须显式选源」。"""
        return source_conflicts(self._remote_results)

    def installed_provenance(self) -> dict[str, tuple[str, str, str | None]]:
        """`{id: (publisher, source_url, signer_key_id)}` — 已装插件的来源身份快照。

        来自 `installed.json`，删源后仍可读（P0-2「来源不可追溯」的修复）。
        """
        return {
            pid: (rec.publisher, rec.source_url, rec.signer_key_id)
            for pid, rec in read_installed(self._plugins_dir).items()
        }

    async def _resolve_remote(
        self,
        plugin_id: str,
        *,
        source_name: str | None,
        getter,
    ) -> tuple[PluginSource, RemotePlugin, SourceFetchResult] | None:
        """解析插件来源；冲突时拒绝静默取先者，必须显式指定源。"""

        def lookup() -> tuple[PluginSource, RemotePlugin] | None:
            if source_name is not None:
                return find_remote_in(self._remote_results, plugin_id, source_name)
            try:
                return find_remote(self._remote_results, plugin_id)
            except RegistryConflictError as exc:
                # 攻击面闸门：绝不因「先出现的源」而静默安装未指定的那个。
                log.warning("插件 %s 来源冲突,拒绝安装: %s", plugin_id, exc)
                return None

        found = lookup()
        # 缓存为空（CLI 单次命令）或显式指定源但缓存里没命中时，现场抓一次。
        if found is None and (source_name is not None or not self._remote_results):
            await self.fetch_remote(getter=getter)
            found = lookup()
        if found is None:
            log.warning("插件 %s 不在任何可解析的源中,无法安装", plugin_id)
            return None
        source, remote = found
        result = next((r for r in self._remote_results if r.source.name == source.name), None)
        if result is None:
            log.warning("插件 %s 的来源 %s 无抓取结果", plugin_id, source.name)
            return None
        return source, remote, result

    async def install(
        self,
        plugin_id: str,
        *,
        source_name: str | None = None,
        getter=None,
    ) -> bool:
        """从已抓取的源安装插件:下载 → 校验 → 原子落盘 → 纳入发现表。

        安装后不自动启用(发现 ≠ 启用的既有契约不变);调用方需要用户确认后
        再 `enable(plugin_id)`。失败一律只记日志 + 返回 False,不破坏已装版本。

        **多源同 id 拒绝静默选择**：未指定 `source_name` 且存在冲突时返回 False,
        调用方必须让用户显式选源（CLI `--source` / UI 选中来源行）。
        """
        resolved = await self._resolve_remote(plugin_id, source_name=source_name, getter=getter)
        if resolved is None:
            return False
        source, remote, result = resolved

        try:
            await install_plugin(
                self._plugins_dir,
                remote,
                source.name,
                api_version=self._api_version,
                getter=getter,
                source_url=source.url,
                signer_key_id=result.signer_key_id,
            )
        except RegistryError as exc:
            log.warning("插件 %s 安装失败: %s", plugin_id, exc)
            return False
        # 新插件进发现表 → DISABLED;refresh_discovered 只在有新增时通知,
        # 覆盖安装(同 id)不新增记录,这里补一次通知让 UI 更新版本号。
        self.refresh_discovered()
        self._notify_state()
        return True

    async def update(self, plugin_id: str, *, getter=None) -> bool:
        """更新已装插件到其**原来源**的新版本（P1-1 更新闭环）。

        绝不复用 install 的「任意选源」路径：否则攻击者加一个同名恶意源、
        用户点「更新」就把官方插件换成恶意包，阶段 B 的冲突闸门会被绕开。
        四道闸门按序拦截，任一不满足都拒绝（返回 False，已装版本不受影响）：

        1. 必须有已装记录，且记录了来源；
        2. 只认安装时锁定的来源（源名 + URL），同名换 URL 视为换源、拒绝；
        3. 源抓取必须是本次成功的（stale 旧快照不得用于更新）；
        4. 远端版本必须更新；已验签插件的新索引必须由**同一 key_id** 验签，
           防「已验证 → 未验证 / 换签名者」的降级。

        底层复用 `install_plugin` 的 SHA256 + zip-slip 防护 + 原子替换回滚。
        """
        installed = read_installed(self._plugins_dir).get(plugin_id)
        if installed is None:
            log.warning("插件 %s 未安装,无法更新", plugin_id)
            return False
        if not installed.source:
            log.warning("插件 %s 无来源记录,无法更新（请先卸载重装）", plugin_id)
            return False

        # 闸门 2：锁定安装时的来源。source_name 与 source_url 双字段比对，
        # 防止「同名源换 URL」把更新变成跨源替换。
        resolved = await self._resolve_remote(
            plugin_id, source_name=installed.source, getter=getter
        )
        if resolved is None:
            return False
        source, remote, result = resolved
        if installed.source_url and installed.source_url != source.url:
            log.warning(
                "插件 %s 来源 URL 已变更（记录 %s / 现 %s）,拒绝更新,请卸载后重装",
                plugin_id,
                installed.source_url,
                source.url,
            )
            return False

        # 闸门 3：stale 快照是上次成功抓取的旧索引,不能据此更新。
        if result.stale:
            log.warning("插件 %s 的源 %s 本次抓取失败（旧快照）,拒绝更新", plugin_id, source.name)
            return False

        # 闸门 4：版本递增 + 签名者一致性。
        if not update_available(installed, remote):
            log.warning(
                "插件 %s 远端版本 %s 不新于已装 %s,无需更新",
                plugin_id,
                remote.version,
                installed.version,
            )
            return False
        if installed.signer_key_id is not None and installed.signer_key_id != result.signer_key_id:
            log.warning(
                "插件 %s 签名者变更（已装 %s / 新 %s）,拒绝更新",
                plugin_id,
                installed.signer_key_id,
                result.signer_key_id,
            )
            return False

        try:
            await install_plugin(
                self._plugins_dir,
                remote,
                source.name,
                api_version=self._api_version,
                getter=getter,
                source_url=source.url,
                signer_key_id=result.signer_key_id,
            )
        except RegistryError as exc:
            log.warning("插件 %s 更新失败: %s", plugin_id, exc)
            return False
        # 覆盖安装不新增发现记录,补一次通知让 UI 拿到新版本号。
        # 代码已换但 Python 模块不热重载 —— 提示由 UI/CLI 负责。
        self.refresh_discovered()
        self._notify_state()
        return True

    def uninstall(self, plugin_id: str) -> bool:
        """卸载插件:先热停用(停任务/退订/注销),再删目录 + 安装记录。

        未发现的插件也能删(按目录名删),但已 ACTIVE 的一定先走 disable 清理
        运行期能力,避免「插件文件没了但 exporter/任务还活着」的幽灵状态。
        """
        rec = self._records.get(plugin_id)
        if rec is not None and rec.state is not PluginState.DISABLED:
            self.disable(plugin_id)
        try:
            removed = uninstall_plugin(self._plugins_dir, plugin_id)
        except RegistryError as exc:
            log.warning("插件 %s 卸载失败: %s", plugin_id, exc)
            return False
        if removed:
            self._records.pop(plugin_id, None)
            self._discovered.pop(plugin_id, None)
        self._notify_state()
        return removed

    # ------------------------------------------------------------------
    # schedule 诊断 / 回收
    # ------------------------------------------------------------------

    def job_status(self, plugin_id: str) -> tuple[JobSnapshot, ...]:
        """某插件的定时任务快照 — 只读,停用 / 激活失败后为空元组。"""
        return self._tasks.snapshot(plugin_id)

    async def drain_tasks(self) -> None:
        """等待已取消任务真正回收(有界超时)。

        `stop_all()` / `deactivate_all()` 是同步钩子,只能发出 cancel;真正
        await 到任务结束必须在 async 上下文做。`runtime.shutdown()` 在关闭
        storage / objects 之前 await 本方法,避免插件任务还在写库就被断连。
        """
        await self._tasks.drain()


# 进程级单例 — GUI / CLI 共用,复用 EXPORTERS 范式。
PLUGIN_HOST = PluginHost()
