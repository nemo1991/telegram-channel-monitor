# mypy: disable-error-code="attr-defined"
"""PluginManagerDialog — 插件管理对话框（3.0.1 起为薄壳）。

3.0.1 把「插件管理」升级为设置页第 8 个独立页签；本对话框保留作兼容入口：
核心面板已抽到 `PluginManagerPanel`，对话框只负责承载 + 关闭按钮 +
退出时退订。所有 panel 属性（`plugin_list` / `btn_toggle` / `config_table`
/ `_on_add_row` 等）经 `__getattr__` 透传，既有交互测试不用改。

设置页改用 `PluginManagerPage`（含源管理子页）；本对话框不再由设置页按钮
打开，但外部代码 / 测试仍可直接构造使用。
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtWidgets import QDialog, QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from tgmonitor.plugins.config import parse_config_value
from tgmonitor.plugins.host import PluginHost
from tgmonitor.ui.widgets.plugin_manager_panel import (
    PluginManagerPanel,
    display_config_value,
)

__all__ = ["PluginManagerDialog", "display_config_value", "parse_config_value"]


class PluginManagerDialog(QDialog):
    """插件管理对话框 — 内部持 Panel，属性透传，关闭时清理订阅。"""

    def __init__(
        self,
        host: PluginHost,
        parent: QWidget | None = None,
        *,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("pluginManagerDialog")
        self.setWindowTitle(self.tr("插件管理"))
        self.resize(720, 480)
        self._panel = PluginManagerPanel(host, self, on_changed=on_changed)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(self._panel, 1)

        btn_close = QPushButton(self.tr("关闭"))
        btn_close.setObjectName("pluginManagerCloseBtn")
        btn_close.clicked.connect(self.accept)
        close_row = QHBoxLayout()
        close_row.addStretch(1)
        close_row.addWidget(btn_close)
        root.addLayout(close_row)

    def __getattr__(self, name: str):
        """把 panel 的公开属性 / 方法透传给对话框调用方（兼容旧 API）。"""
        # _panel 在 __init__ 里赋值；构造早期 Qt 可能查询自身属性，避免递归。
        if name == "_panel":
            raise AttributeError(name)
        return getattr(self.__dict__["_panel"], name)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._panel.cleanup()
        super().closeEvent(event)
