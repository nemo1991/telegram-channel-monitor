# mypy: disable-error-code="attr-defined"
"""PluginManagerPanel — 可嵌入的插件管理面板（3.0.1）。

从原 `PluginManagerDialog` 抽出"列表 + 详情 + 启停 + KV 配置"的核心面板，
使对话框与设置页第 8 个页签**复用同一份实现**：
- `PluginManagerDialog`：薄壳 + 关闭按钮（兼容既有交互测试）；
- `PluginManagerPage`：设置页「插件管理」页签的「已安装插件」子页。

约定不变：只经 `PluginHost` 公开 API 操作；真热切换；KV value 按 JSON
字面量解析保类型；状态订阅在 `cleanup()` 退订,单例不持有已销毁 widget。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tgmonitor.plugins.config import parse_config_value
from tgmonitor.plugins.host import PluginState

if TYPE_CHECKING:
    from tgmonitor.plugins.host import PluginHost


def display_config_value(value: object) -> str:
    """配置值 → 表格显示文本 — 字符串裸显,其它类型 JSON 序列化。"""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (ValueError, TypeError):
        return str(value)


_STATE_LABELS = {
    PluginState.ACTIVE: "已启用",
    PluginState.DISABLED: "已停用",
    PluginState.FAILED: "失败",
    PluginState.DISCOVERED: "已发现",
}


class PluginManagerPanel(QWidget):
    """插件管理面板 — 构造注入 host,不碰单例之外的全局状态。"""

    def __init__(
        self,
        host: PluginHost,
        parent: QWidget | None = None,
        *,
        on_changed: Callable[[], None] | None = None,
        show_heading: bool = True,
    ) -> None:
        super().__init__(parent)
        self._host = host
        self._on_changed = on_changed
        # 对话框没有页签,需要「已发现插件」标题标识左栏;设置页页签已叫
        # 「已安装插件」,再显示就是冗余子标题,由调用方传 False 隐藏。
        self._show_heading = show_heading
        self._unsubscribe: Callable[[], None] | None = None
        self._selected_id: str | None = None
        self.setObjectName("pluginManagerPanel")
        self._build()
        self._refresh()
        self._unsubscribe = host.subscribe_state(self._refresh)

    def cleanup(self) -> None:
        """退订宿主状态通知 — 容器关闭 / 销毁时调用（幂等）。"""
        unsub = self._unsubscribe
        if callable(unsub):
            unsub()
        self._unsubscribe = None

    def _build(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(16)

        left = QVBoxLayout()
        if self._show_heading:
            left.addWidget(QLabel(self.tr("已发现插件")))
        self.plugin_list = QListWidget()
        self.plugin_list.setObjectName("pluginManagerList")
        self.plugin_list.currentItemChanged.connect(self._on_plugin_selected)
        left.addWidget(self.plugin_list, 1)
        btn_refresh = QPushButton(self.tr("重新发现"))
        btn_refresh.setObjectName("pluginManagerRefreshBtn")
        btn_refresh.setToolTip(self.tr("扫描新安装 / 移除的插件"))
        btn_refresh.clicked.connect(self._on_refresh_discovered)
        left.addWidget(btn_refresh)
        root.addLayout(left, 1)

        right = QVBoxLayout()
        self.lbl_title = QLabel(self.tr("选择一个插件"))
        self.lbl_title.setObjectName("pluginManagerTitle")
        right.addWidget(self.lbl_title)
        self.lbl_meta = QLabel("")
        self.lbl_meta.setWordWrap(True)
        self.lbl_meta.setObjectName("pluginManagerMeta")
        right.addWidget(self.lbl_meta)

        toggle_row = QHBoxLayout()
        self.btn_toggle = QPushButton(self.tr("启用"))
        self.btn_toggle.setObjectName("pluginManagerToggleBtn")
        self.btn_toggle.setEnabled(False)
        self.btn_toggle.clicked.connect(self._on_toggle)
        toggle_row.addWidget(self.btn_toggle)
        self.lbl_hint = QLabel("")
        self.lbl_hint.setObjectName("pluginManagerHint")
        toggle_row.addWidget(self.lbl_hint, 1)
        right.addLayout(toggle_row)

        right.addWidget(QLabel(self.tr("配置(值按 JSON 字面量解析)")))
        self.config_table = QTableWidget(0, 2)
        self.config_table.setObjectName("pluginManagerConfigTable")
        self.config_table.setHorizontalHeaderLabels([self.tr("键"), self.tr("值")])
        self.config_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents
        )
        self.config_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.config_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        right.addWidget(self.config_table, 1)

        config_btn_row = QHBoxLayout()
        btn_add = QPushButton(self.tr("添加行"))
        btn_add.setObjectName("pluginManagerAddRowBtn")
        btn_add.clicked.connect(self._on_add_row)
        config_btn_row.addWidget(btn_add)
        btn_remove = QPushButton(self.tr("删除行"))
        btn_remove.setObjectName("pluginManagerRemoveRowBtn")
        btn_remove.clicked.connect(self._on_remove_row)
        config_btn_row.addWidget(btn_remove)
        config_btn_row.addStretch(1)
        self.btn_save_config = QPushButton(self.tr("保存配置"))
        self.btn_save_config.setObjectName("pluginManagerSaveConfigBtn")
        self.btn_save_config.setEnabled(False)
        self.btn_save_config.clicked.connect(self._on_save_config)
        config_btn_row.addWidget(self.btn_save_config)
        right.addLayout(config_btn_row)
        root.addLayout(right, 2)

    # ---- 呈现 ----

    def _refresh(self) -> None:
        current = self._selected_id
        records = self._host.records()
        self.plugin_list.blockSignals(True)
        self.plugin_list.clear()
        for pid, rec in sorted(records.items()):
            item = QListWidgetItem(
                f"{rec.manifest.name or pid}  [{_STATE_LABELS.get(rec.state, rec.state.value)}]"
            )
            item.setData(Qt.ItemDataRole.UserRole, pid)
            self.plugin_list.addItem(item)
        self.plugin_list.blockSignals(False)

        target_row = 0
        for i in range(self.plugin_list.count()):
            if self.plugin_list.item(i).data(Qt.ItemDataRole.UserRole) == current:
                target_row = i
                break
        if self.plugin_list.count():
            self.plugin_list.setCurrentRow(target_row)
        else:
            self._selected_id = None
            self._show_empty()

    def _show_empty(self) -> None:
        self.lbl_title.setText(self.tr("选择一个插件"))
        self.lbl_meta.setText("")
        self.btn_toggle.setEnabled(False)
        self.config_table.setRowCount(0)
        self.btn_save_config.setEnabled(False)

    def _on_plugin_selected(self, current: QListWidgetItem | None, _prev) -> None:
        if current is None:
            self._selected_id = None
            self._show_empty()
            return
        pid = str(current.data(Qt.ItemDataRole.UserRole))
        self._selected_id = pid
        rec = self._host.records().get(pid)
        if rec is None:
            self._show_empty()
            return
        m = rec.manifest
        self.lbl_title.setText(f"{m.name or pid} · {pid}")
        caps = ", ".join(m.capabilities) or self.tr("无")
        meta = self.tr("版本 {v} · 来源 {src} · 能力 {caps} · 状态 {state}").format(
            v=m.version,
            src=rec.source,
            caps=caps,
            state=_STATE_LABELS.get(rec.state, rec.state.value),
        )
        if m.description:
            meta += f"\n{m.description}"
        # 来源身份来自 installed.json：删源后仍可追溯，且签名状态与声明分开展示。
        publisher, source_url, signer = self._host.installed_provenance().get(pid, ("", "", None))
        if publisher or signer or source_url:
            identity = publisher or self.tr("未声明发布者")
            identity += f" · {self.tr('已验证')}({signer})" if signer else f" · {self.tr('未验证')}"
            meta += f"\n{self.tr('来源身份')}: {identity}"
            if source_url and not signer:
                meta += f"\n{source_url}"
        if rec.error:
            meta += f"\n{self.tr('错误')}: {rec.error}"
        self.lbl_meta.setText(meta)

        is_active = rec.state is PluginState.ACTIVE
        self.btn_toggle.setText(self.tr("停用") if is_active else self.tr("启用"))
        self.btn_toggle.setEnabled(True)
        self.lbl_hint.setText("")

        config = self._host.config_for(pid)
        self.config_table.setRowCount(0)
        for key, value in sorted(config.items()):
            row = self.config_table.rowCount()
            self.config_table.insertRow(row)
            self.config_table.setItem(row, 0, QTableWidgetItem(str(key)))
            self.config_table.setItem(row, 1, QTableWidgetItem(display_config_value(value)))
        self.btn_save_config.setEnabled(True)

    # ---- 操作 ----

    def _on_refresh_discovered(self) -> None:
        fresh = self._host.refresh_discovered()
        self.lbl_hint.setText(
            self.tr("发现 {n} 个新插件").format(n=len(fresh)) if fresh else self.tr("没有新插件")
        )

    def _on_toggle(self) -> None:
        pid = self._selected_id
        if pid is None:
            return
        rec = self._host.records().get(pid)
        if rec is None:
            return
        if rec.state is PluginState.ACTIVE:
            self._host.disable(pid)
            self.lbl_hint.setText(self.tr("已停用(即时生效)"))
        else:
            ok = self._host.enable(pid)
            self.lbl_hint.setText(
                self.tr("已启用(即时生效)") if ok else self.tr("启用失败,详见日志")
            )
        self._notify_changed()

    def _on_add_row(self) -> None:
        if self._selected_id is None:
            return
        row = self.config_table.rowCount()
        self.config_table.insertRow(row)
        key_item = QTableWidgetItem("")
        self.config_table.setItem(row, 0, key_item)
        self.config_table.setItem(row, 1, QTableWidgetItem(""))
        self.config_table.editItem(key_item)

    def _on_remove_row(self) -> None:
        row = self.config_table.currentRow()
        if row >= 0:
            self.config_table.removeRow(row)

    def _on_save_config(self) -> None:
        pid = self._selected_id
        if pid is None:
            return
        data: dict[str, object] = {}
        for row in range(self.config_table.rowCount()):
            key_item = self.config_table.item(row, 0)
            value_item = self.config_table.item(row, 1)
            key = key_item.text().strip() if key_item is not None else ""
            if not key:
                continue
            raw = value_item.text() if value_item is not None else ""
            data[key] = parse_config_value(raw)
        try:
            self._host.save_config(pid, data)
        except (OSError, TypeError, ValueError) as exc:
            self.lbl_hint.setText(self.tr("配置保存失败: {err}").format(err=exc))
            return
        self.lbl_hint.setText(self.tr("配置已保存"))

    def _notify_changed(self) -> None:
        cb = self._on_changed
        if callable(cb):
            cb()
