"""官方源金丝雀插件 — 只做一件事：被真实加载以证明发布链路通。

顶层零 Qt（与 examples/ 示例同样的约束），只实现最小 Plugin 契约。CI 的发布
流水线把它打包、签名、部署；集成测试从产物索引安装它并确认 `discover_local`
能发现，任何一环断开都会被抓住。
"""

from __future__ import annotations

from tgmonitor.core.events import MessageReceived
from tgmonitor.plugins.api import PluginContext, PluginManifest


class RegistryCanaryPlugin:
    """最小可加载插件：订阅一个事件，统计消息数。"""

    manifest = PluginManifest(
        id="registry_canary",
        name="发布链路金丝雀",
        version="1.0.0",
        min_app_version="3.0.0",
        capabilities=("events",),
        description="验证官方源签名索引全链路的最小插件",
    )

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self.message_count = 0

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        ctx.bus.subscribe(MessageReceived, self._on_message)

    def deactivate(self) -> None:
        self._ctx = None

    async def _on_message(self, _event: MessageReceived) -> None:
        self.message_count += 1
