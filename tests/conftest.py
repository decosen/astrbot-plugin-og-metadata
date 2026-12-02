"""测试桩：未安装 AstrBot 时注入最小可用的 astrbot 模块。

只实现 main.py 用到的接口，便于在本仓库的独立 .venv 中运行纯逻辑测试；
已安装 AstrBot 的环境中不会生效。
"""

import sys
import types


def _install_astrbot_stub() -> None:
    try:
        import astrbot
    except ModuleNotFoundError:
        pass
    else:
        return

    class AstrBotConfig(dict):
        pass

    class Context:
        pass

    class Star:
        def __init__(self, context, config=None):
            self.context = context
            self.config = config

    class AstrMessageEvent:
        pass

    class EventMessageType:
        ALL = "all"

    def event_message_type(*_args, **_kwargs):
        def decorator(func):
            return func

        return decorator

    class Image:
        def __init__(self, data=None, **_kwargs):
            self.data = data

        @staticmethod
        def fromBytes(data):
            return Image(bytes(data))

    class Plain:
        def __init__(self, text="", **_kwargs):
            self.text = text

    class Reply:
        def __init__(self, id="", **_kwargs):
            self.id = id

    class Logger:
        def debug(self, *_args, **_kwargs):
            pass

        def info(self, *_args, **_kwargs):
            pass

        def warning(self, *_args, **_kwargs):
            pass

        def error(self, *_args, **_kwargs):
            pass

    astrbot = types.ModuleType("astrbot")
    astrbot.__path__ = []

    api = types.ModuleType("astrbot.api")
    api.__path__ = []
    api.AstrBotConfig = AstrBotConfig
    api.logger = Logger()

    message_components = types.ModuleType("astrbot.api.message_components")
    message_components.Image = Image
    message_components.Plain = Plain
    message_components.Reply = Reply

    event = types.ModuleType("astrbot.api.event")
    event.AstrMessageEvent = AstrMessageEvent

    event_filter = types.ModuleType("astrbot.api.event.filter")
    event_filter.EventMessageType = EventMessageType
    event_filter.event_message_type = event_message_type
    event.filter = event_filter

    star = types.ModuleType("astrbot.api.star")
    star.Context = Context
    star.Star = Star

    api.message_components = message_components
    api.event = event
    api.star = star
    astrbot.api = api

    sys.modules.update(
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.message_components": message_components,
            "astrbot.api.event": event,
            "astrbot.api.event.filter": event_filter,
            "astrbot.api.star": star,
        }
    )


_install_astrbot_stub()
