"""v2.0.7 FR-04/FR-05/FR-10 契约 — 设置页白底、无页标题、卡片内标题、布局规整。

- 页面级「设置」标题删除,页面与滚动内容白底;
- 6 个 FormSection 挂 settingsSection objectName,标题由 QSS 画在卡片内左上;
- 监听频道管理分组保持 settingsChannelMonitorGroup,同样内移;
- 全局 QGroupBox 规则不动(大盘 dashPanel 与设置页各走专属选择器);
- 卡片内边距 / 表单行距 / 分组间距统一。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QGroupBox

from tests.fixtures._real_window import build_real_main_window
from tgmonitor.ui.widgets.settings_page import SettingsPage

_QSS_PATH = Path(__file__).resolve().parents[1] / "src/tgmonitor/ui/resources/style.qss"


def test_all_sections_have_dedicated_object_names(qapp, qloop, tmp_path):
    win = build_real_main_window(qloop, tmp_path)
    settings = win.findChild(SettingsPage)
    assert settings is not None

    groups = settings.findChildren(QGroupBox)
    # 3.0.1:插件管理从账户组按钮升级为第 8 个独立页签（6 FormSection +
    # 监听频道 + 插件管理）。
    assert len(groups) == 8
    form_sections = [g for g in groups if g.objectName() == "settingsSection"]
    monitor = [g for g in groups if g.objectName() == "settingsChannelMonitorGroup"]
    plugins = [g for g in groups if g.objectName() == "settingsPluginManagerGroup"]
    assert len(form_sections) == 6
    assert len(monitor) == 1
    assert len(plugins) == 1
    assert not any(g.objectName() == "dashPanel" for g in groups)
    win.close()


def test_plugin_manager_card_style_and_seamless_tabs() -> None:
    """3.0.1:插件管理必须命中设置卡片的圆角 / 内标题规则,页签无缝接内容。

    漏掉 objectName 会回落到全局 QGroupBox(margin-top:14px + ::title
    origin:margin),标题骑到框外、圆角由 10px 掉到 8px;QTabWidget 此前
    全局无规则,落回 Qt 默认直角面板。pane 若用正 margin 分离页签会出现
    横线缝隙,直接去掉边框又丢了子面板外框 —— 三者都在实际截图里复现过。
    正解是保留圆角外框,用负 margin 让选中页签与顶边框叠合 1px。
    """
    # 与 app.py 一致先替换占位符,否则 {accent} 里的 } 会被当成规则结尾。
    qss = (
        _QSS_PATH.read_text("utf-8")
        .replace("{accent}", "#5b9cf5")
        .replace("{accentHover}", "#4a8be4")
    )

    card_rule = qss.split("QGroupBox#settingsPluginManagerGroup {", 1)[1].split("}", 1)[0]
    assert "border-radius: 10px" in card_rule
    assert "margin-top: 0" in card_rule
    assert "padding: 0" in card_rule

    title_rule = qss.split("QGroupBox#settingsPluginManagerGroup::title {", 1)[1].split("}", 1)[0]
    assert "subcontrol-origin: padding" in title_rule
    assert "top: 10px" in title_rule
    assert "left: 16px" in title_rule

    pane_rule = qss.split("QTabWidget#pluginManagerTabs::pane {", 1)[1].split("}", 1)[0]
    assert "border: 1px solid #e2e4e9" in pane_rule
    assert "border-radius: 8px" in pane_rule
    assert "margin-top: -1px" in pane_rule

    selected_rule = qss.split("QTabWidget#pluginManagerTabs > QTabBar::tab:selected {", 1)[1].split(
        "}", 1
    )[0]
    assert "margin-bottom: -1px" in selected_rule
