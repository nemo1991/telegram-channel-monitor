# mypy: disable-error-code="attr-defined"
"""PluginManagerPage — 设置页第 8 个独立页签（3.0.1）。

两个子页：
- **已安装插件**：复用 `PluginManagerPanel`（列表 / 启停 / KV 配置 / 重新发现）；
- **插件源**：源列表 + 添加/删除 + 刷新远端索引 + 远端插件列表 + 一键安装。

网络操作（抓取索引 / 下载 zip）经 `run_coro` 推到 loop，
`fetch_remote` / `install` 内部已用 `asyncio.to_thread` 避开阻塞事件循环。
UI 只经 `PluginHost` 公开 API 操作，不碰 sources.json / installed.json 细节。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from tgmonitor.plugins.registry import InstalledPlugin, is_https_url, update_available
from tgmonitor.ui.async_bridge import run_coro
from tgmonitor.ui.widgets.plugin_manager_panel import PluginManagerPanel

if TYPE_CHECKING:
    from tgmonitor.plugins.host import PluginHost
    from tgmonitor.plugins.registry import RemotePlugin, SourceFetchResult

log = logging.getLogger(__name__)


class PluginManagerPage(QWidget):
    """设置页「插件管理」页签 — 构造注入 host + loop，关闭时退订。"""

    def __init__(
        self,
        host: PluginHost,
        loop: asyncio.AbstractEventLoop,
        parent: QWidget | None = None,
        *,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("pluginManagerPage")
        self._host = host
        self.host = host  # 只读便捷引用（诊断 / 测试）
        self._loop = loop
        self._on_changed = on_changed
        self._selected_remote: str | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        tabs = QTabWidget()
        tabs.setObjectName("pluginManagerTabs")
        self.plugin_manager_tabs = tabs  # 诊断 / 测试便捷引用
        tabs.addTab(self._build_installed_tab(), self.tr("已安装插件"))
        tabs.addTab(self._build_sources_tab(), self.tr("插件源"))
        root.addWidget(tabs, 1)

        self._hosts_unsub: Callable[[], None] | None = host.subscribe_state(self._refresh_sources)
        self._refresh_sources()

    def cleanup(self) -> None:
        self._installed_panel.cleanup()
        unsub = self._hosts_unsub
        if callable(unsub):
            unsub()
        self._hosts_unsub = None

    # ------------------------------------------------------------------
    # 子页一：已安装插件（复用 panel）
    # ------------------------------------------------------------------

    def _build_installed_tab(self) -> QWidget:
        tab = QWidget()
        tab.setObjectName("pluginInstalledTab")
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 0, 0, 0)
        self._installed_panel = PluginManagerPanel(
            self._host,
            tab,
            on_changed=self._notify_changed,
            show_heading=False,  # 页签已叫「已安装插件」,不再重复子标题
        )
        layout.addWidget(self._installed_panel, 1)
        return tab

    # ------------------------------------------------------------------
    # 子页二：插件源
    # ------------------------------------------------------------------

    def _build_sources_tab(self) -> QWidget:
        tab = QWidget()
        tab.setObjectName("pluginSourcesTab")
        root = QHBoxLayout(tab)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(16)

        # ---- 左：源列表 + 增/删/刷新 ----
        # 页签名已是「插件源」,不再放同名 QLabel 重复占垂直空间。
        left = QVBoxLayout()
        self.source_list = QListWidget()
        self.source_list.setObjectName("pluginSourceList")
        self.source_list.currentItemChanged.connect(self._on_source_selected)
        left.addWidget(self.source_list, 1)

        add_row = QHBoxLayout()
        self.source_name_edit = QLineEdit()
        self.source_name_edit.setObjectName("pluginSourceNameInput")
        self.source_name_edit.setPlaceholderText(self.tr("源名称(如 官方)"))
        self.source_url_edit = QLineEdit()
        self.source_url_edit.setObjectName("pluginSourceUrlInput")
        self.source_url_edit.setPlaceholderText(self.tr("https://example.com/plugins"))
        add_row.addWidget(self.source_name_edit, 1)
        add_row.addWidget(self.source_url_edit, 2)
        left.addLayout(add_row)

        btn_row = QHBoxLayout()
        btn_add = QPushButton(self.tr("添加源"))
        self.plugin_source_add_btn = btn_add  # 诊断 / 测试便捷引用
        btn_add.setObjectName("pluginSourceAddBtn")
        btn_add.clicked.connect(self._on_add_source)
        btn_del = QPushButton(self.tr("删除源"))
        btn_del.setObjectName("pluginSourceRemoveBtn")
        btn_del.clicked.connect(self._on_remove_source)
        btn_refresh = QPushButton(self.tr("刷新插件列表"))
        btn_refresh.setObjectName("pluginSourceRefreshBtn")
        btn_refresh.setToolTip(self.tr("从所有源拉取最新 index.json"))
        btn_refresh.clicked.connect(self._on_fetch_remote)
        for btn in (btn_add, btn_del, btn_refresh):
            btn_row.addWidget(btn)
        left.addLayout(btn_row)
        root.addLayout(left, 1)

        # ---- 右：远端插件目录 ----
        right = QVBoxLayout()
        self.lbl_source_status = QLabel(self.tr("添加源后点「刷新插件列表」"))
        self.lbl_source_status.setObjectName("pluginSourceStatus")
        self.lbl_source_status.setWordWrap(True)
        right.addWidget(self.lbl_source_status)

        self.remote_table = QTableWidget(0, 4)
        self.remote_table.setObjectName("pluginRemoteTable")
        self.remote_table.setHorizontalHeaderLabels(
            [self.tr("名称"), self.tr("ID"), self.tr("版本"), self.tr("来源")]
        )
        self.remote_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.remote_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.remote_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.remote_table.currentCellChanged.connect(self._on_remote_selected)
        right.addWidget(self.remote_table, 1)

        remote_btn_row = QHBoxLayout()
        self.btn_install = QPushButton(self.tr("安装选中插件"))
        self.btn_install.setObjectName("pluginRemoteInstallBtn")
        self.btn_install.setEnabled(False)
        self.btn_install.clicked.connect(self._on_install)
        remote_btn_row.addWidget(self.btn_install)
        self.btn_update = QPushButton(self.tr("更新选中插件"))
        self.btn_update.setObjectName("pluginRemoteUpdateBtn")
        self.btn_update.setEnabled(False)
        self.btn_update.setToolTip(self.tr("只从该插件原先安装的来源更新,需重启生效"))
        self.btn_update.clicked.connect(self._on_update)
        remote_btn_row.addWidget(self.btn_update)
        self.btn_uninstall = QPushButton(self.tr("卸载选中插件"))
        self.btn_uninstall.setObjectName("pluginRemoteUninstallBtn")
        self.btn_uninstall.setEnabled(False)
        self.btn_uninstall.clicked.connect(self._on_uninstall)
        remote_btn_row.addWidget(self.btn_uninstall)
        remote_btn_row.addStretch(1)
        right.addLayout(remote_btn_row)

        self.lbl_remote_hint = QLabel("")
        self.lbl_remote_hint.setObjectName("pluginRemoteHint")
        self.lbl_remote_hint.setWordWrap(True)
        right.addWidget(self.lbl_remote_hint)
        root.addLayout(right, 2)
        return tab

    # ---- 呈现 ----

    def _fill_remote_row(
        self,
        row: int,
        result: SourceFetchResult,
        remote: RemotePlugin,
        installed: dict[str, str],
        conflicts: dict[str, tuple[str, ...]],
    ) -> None:
        """填充远端表格一行（名称 / ID / 版本 / 来源身份）。"""
        self.remote_table.setItem(row, 0, QTableWidgetItem(remote.name))
        id_item = QTableWidgetItem(remote.id)
        id_item.setData(Qt.ItemDataRole.UserRole, result.source.name)
        # UserRole+1 存「可更新」布尔 —— 选中行时据此启用更新按钮。
        updatable = False
        if remote.id in installed:
            updatable = update_available(
                InstalledPlugin(id=remote.id, version=installed[remote.id], source=""),
                remote,
            )
        id_item.setData(Qt.ItemDataRole.UserRole + 1, updatable)
        self.remote_table.setItem(row, 1, id_item)

        version = remote.version
        if remote.id in installed:
            version += f" (已装 {installed[remote.id]})"
            if updatable:
                version += " · 可更新"
        self.remote_table.setItem(row, 2, QTableWidgetItem(version))

        # 身份分两层呈现：签名 key_id 是密码学证明，publisher 只是声明值。
        # 二者不可混为一谈——显示「发布者 X」绝不等于「已验证」。
        source_label = result.source.name
        if result.signer_key_id:
            source_label += f" · {self.tr('已验证')}({result.signer_key_id})"
        else:
            source_label += f" · {self.tr('未验证')}"
        if remote.id in conflicts:
            source_label += f" · {self.tr('同名冲突')}"
        source_item = QTableWidgetItem(source_label)
        # 每行都带上来源名：安装时显式传回宿主，杜绝多源同 id 静默取先者。
        source_item.setData(Qt.ItemDataRole.UserRole, result.source.name)
        source_item.setToolTip(
            self.tr("源: {name}\nURL: {url}\n发布者声明: {pub}\n签名: {sig}").format(
                name=result.source.name,
                url=result.source.url,
                pub=result.publisher or self.tr("未声明"),
                sig=result.signer_key_id or self.tr("未验证（不要安装不明来源插件）"),
            )
        )
        self.remote_table.setItem(row, 3, source_item)

    def _refresh_sources(self) -> None:
        """宿主状态变更 / 源变更后重绘源列表 + 远端目录。"""
        current = self._selected_remote
        self.source_list.blockSignals(True)
        self.source_list.clear()
        for name, url in self._host.sources():
            item = QListWidgetItem(f"{name} — {url}")
            item.setData(Qt.ItemDataRole.UserRole, name)
            item.setToolTip(url)
            self.source_list.addItem(item)
        self.source_list.blockSignals(False)

        installed = self._host.installed_versions()
        conflicts = self._host.source_conflicts()
        self.remote_table.blockSignals(True)
        self.remote_table.setRowCount(0)
        errors: list[str] = []
        stale_sources: list[str] = []
        for result in self._host.remote_results():
            if result.error:
                errors.append(f"{result.source.name}: {result.error}")
            if result.stale:
                stale_sources.append(result.source.name)
            for remote in result.plugins:
                row = self.remote_table.rowCount()
                self.remote_table.insertRow(row)
                self._fill_remote_row(row, result, remote, installed, conflicts)
        self.remote_table.blockSignals(False)

        if errors and stale_sources:
            # P1-2:失败源保留旧快照 —— 明确告知用户列表可能是上一次成功的结果。
            self.lbl_source_status.setText(
                self.tr("部分源暂时不可用(显示上次成功的缓存): {errors}").format(
                    errors="; ".join(errors)
                )
            )
        elif errors:
            self.lbl_source_status.setText(
                self.tr("部分源抓取失败: {errors}").format(errors="; ".join(errors))
            )
        elif conflicts:
            self.lbl_source_status.setText(
                self.tr("{n} 组插件同名(不同源),请选中具体来源行再安装").format(n=len(conflicts))
            )
        elif self._host.remote_results():
            self.lbl_source_status.setText(
                self.tr("共 {n} 个源 · {m} 个可安装插件").format(
                    n=len(self._host.remote_results()),
                    m=self.remote_table.rowCount(),
                )
            )

        # 保留选中行
        for row in range(self.remote_table.rowCount()):
            id_cell = self.remote_table.item(row, 1)
            if id_cell is not None and id_cell.text() == current:
                self.remote_table.selectRow(row)
                break

    def _on_source_selected(self, current: QListWidgetItem | None, _prev) -> None:
        if current is not None:
            self.source_url_edit.setText(current.toolTip())
            self.source_name_edit.setText(str(current.data(Qt.ItemDataRole.UserRole)))

    def _on_remote_selected(self, row: int, _col: int, _prev_row: int, _prev_col: int) -> None:
        has_selection = row >= 0
        self.btn_install.setEnabled(has_selection)
        pid = self._remote_id_at(row)
        self.btn_uninstall.setEnabled(
            has_selection and pid is not None and pid in self._host.records()
        )
        id_item = self.remote_table.item(row, 1) if has_selection else None
        updatable = (
            bool(id_item.data(Qt.ItemDataRole.UserRole + 1)) if id_item is not None else False
        )
        self.btn_update.setEnabled(has_selection and pid is not None and updatable)

    def _remote_id_at(self, row: int) -> str | None:
        item = self.remote_table.item(row, 1) if row >= 0 else None
        return item.text() if item is not None else None

    def _remote_source_at(self, row: int) -> str | None:
        """选中行的来源名 — 安装时必须显式传给宿主，冲突时由用户的选择定夺。"""
        item = self.remote_table.item(row, 3) if row >= 0 else None
        if item is None:
            return None
        data = item.data(Qt.ItemDataRole.UserRole)
        return str(data) if data else None

    # ---- 源操作 ----

    def _on_add_source(self) -> None:
        name = self.source_name_edit.text().strip()
        url = self.source_url_edit.text().strip()
        if not name or not is_https_url(url):
            QMessageBox.warning(
                self,
                self.tr("无法添加源"),
                self.tr("源名称不能为空,URL 必须是合法的 HTTPS 地址。"),
            )
            return
        try:
            self._host.add_source(name, url)
        except ValueError as exc:
            QMessageBox.warning(self, self.tr("无法添加源"), str(exc))
            return
        self.source_name_edit.clear()
        self.source_url_edit.clear()
        self.lbl_remote_hint.setText(self.tr("源已添加,点「刷新插件列表」拉取插件。"))

    def _on_remove_source(self) -> None:
        item = self.source_list.currentItem()
        if item is None:
            return
        name = str(item.data(Qt.ItemDataRole.UserRole))
        self._host.remove_source(name)
        self.lbl_remote_hint.setText(self.tr("源已删除(已安装插件不受影响)。"))

    def _on_fetch_remote(self) -> None:
        self.lbl_source_status.setText(self.tr("正在拉取插件索引…"))
        run_coro(
            self._loop,
            self._host.fetch_remote(),
            on_success=lambda _results: self.lbl_source_status.setText(self.tr("插件列表已更新")),
            on_error=lambda exc: self.lbl_source_status.setText(
                self.tr("拉取失败: {err}").format(err=exc)
            ),
            error_label="fetch_plugin_sources",
        )

    # ---- 安装 / 卸载 ----

    def _on_install(self) -> None:
        row = self.remote_table.currentRow()
        pid = self._remote_id_at(row)
        source_name = self._remote_source_at(row)
        if pid is None or source_name is None:
            return
        self.btn_install.setEnabled(False)
        self.lbl_remote_hint.setText(
            self.tr("正在从 {src} 安装 {pid}…").format(src=source_name, pid=pid)
        )

        def _done(ok: bool) -> None:
            self.btn_install.setEnabled(True)
            if ok:
                self.lbl_remote_hint.setText(
                    self.tr("已安装 {pid}(默认未启用,可在「已安装插件」页启用)").format(pid=pid)
                )
                self._notify_changed()
            else:
                self.lbl_remote_hint.setText(self.tr("安装失败: 校验未通过或网络错误,详见日志"))

        run_coro(
            self._loop,
            self._host.install(pid, source_name=source_name),
            on_success=_done,
            on_error=lambda exc: self.lbl_remote_hint.setText(
                self.tr("安装失败: {err}").format(err=exc)
            ),
            error_label="install_plugin",
        )

    def _on_update(self) -> None:
        row = self.remote_table.currentRow()
        pid = self._remote_id_at(row)
        if pid is None:
            return
        self.btn_update.setEnabled(False)
        self.lbl_remote_hint.setText(self.tr("正在更新 {pid}…").format(pid=pid))

        def _done(ok: bool) -> None:
            self.btn_update.setEnabled(True)
            if ok:
                self.lbl_remote_hint.setText(
                    self.tr("已更新 {pid}(代码变更需重启应用后生效)").format(pid=pid)
                )
                self._notify_changed()
            else:
                self.lbl_remote_hint.setText(
                    self.tr("更新失败: 已是最新 / 来源不可用 / 签名者变更,详见日志")
                )

        # host.update 内部锁定已装记录的来源 —— 不传选中行来源,
        # 避免「选中恶意同名源行点更新」把官方插件换掉。
        run_coro(
            self._loop,
            self._host.update(pid),
            on_success=_done,
            on_error=lambda exc: self.lbl_remote_hint.setText(
                self.tr("更新失败: {err}").format(err=exc)
            ),
            error_label="update_plugin",
        )

    def _on_uninstall(self) -> None:
        pid = self._remote_id_at(self.remote_table.currentRow())
        if pid is None:
            return
        answer = QMessageBox.question(
            self,
            self.tr("确认卸载"),
            self.tr("卸载插件 {pid}?本地配置与启用状态会一并移除。").format(pid=pid),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        ok = self._host.uninstall(pid)
        self.lbl_remote_hint.setText(
            self.tr("已卸载 {pid}").format(pid=pid)
            if ok
            else self.tr("卸载失败: 目录不存在或路径非法")
        )
        self._notify_changed()

    def _notify_changed(self) -> None:
        cb = self._on_changed
        if callable(cb):
            cb()
