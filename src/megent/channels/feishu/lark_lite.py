"""只加载飞书 SDK（lark-oapi 1.7.5）里 MEgent 用得到的那几块。

`import lark_oapi` 会把 62 个业务（人事、招聘、邮箱……）的全部接口和事件模型一起导入，一万多个模块，
常驻内存约 170 MB；MEgent 只用即时消息 v1 的几个接口、长连接客户端和 3 种事件（收消息、点卡片、点菜单），
只加载这些约 35 MB。

做法：在任何地方导入 lark_oapi 之前，把它的顶层包、`lark_oapi.api` 和各业务的版本包先登记成"空壳包"
（只带路径，不执行它们的 __init__.py），之后导入具体子模块时就只加载这一条链上的文件；事件分发器换成下面
只认这 3 种事件的 LiteDispatcher（SDK 自带的那个一导入就要加载 24 个业务的事件模型）。

lark_oapi 已经被别处整个导入过、或者装的不是 1.7.5（空壳包依赖它的目录结构）时什么都不改，
下面这些名字照样能用，只是省不下内存。
"""
from __future__ import annotations

import importlib.machinery
import importlib.metadata
import importlib.util
import os
import sys
from types import SimpleNamespace
from typing import Any, Callable

PINNED_VERSION = "1.7.5"
# 这一个版本包要整个用（它的 __init__ 导出发消息要的 Request/Body 类）；别的业务版本包都只当空壳
_FULL_PACKAGES = {"lark_oapi.api.im.v1"}


def _stub_package(name: str, path: str) -> None:
    spec = importlib.machinery.ModuleSpec(name, None, is_package=True)
    spec.submodule_search_locations = [path]
    module = importlib.util.module_from_spec(spec)
    module.__path__ = [path]
    sys.modules[name] = module
    parent, _, child = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], child, module)


def _install() -> bool:
    """登记空壳包；成功返回 True。lark_oapi 已导入或版本不对时返回 False、什么都不做。"""
    if "lark_oapi" in sys.modules:
        return False
    try:
        if importlib.metadata.version("lark-oapi") != PINNED_VERSION:
            return False
    except importlib.metadata.PackageNotFoundError:
        return False
    spec = importlib.util.find_spec("lark_oapi")
    if spec is None or not spec.submodule_search_locations:
        return False
    root = list(spec.submodule_search_locations)[0]
    _stub_package("lark_oapi", root)
    api_root = os.path.join(root, "api")
    _stub_package("lark_oapi.api", api_root)
    for service in sorted(os.listdir(api_root)):
        service_dir = os.path.join(api_root, service)
        if service.startswith("_") or not os.path.isdir(service_dir):
            continue
        _stub_package(f"lark_oapi.api.{service}", service_dir)
        for version in sorted(os.listdir(service_dir)):
            name = f"lark_oapi.api.{service}.{version}"
            if (version.startswith("v") and os.path.isdir(os.path.join(service_dir, version))
                    and name not in _FULL_PACKAGES):
                _stub_package(name, os.path.join(service_dir, version))
    # ws/client.py 只拿 EventDispatcherHandler 这个名字做类型标注：给它一个不连带加载事件模型的模块
    import lark_oapi.event                                                    # noqa: F401  （空的 __init__）
    _stub_package("lark_oapi.event.dispatcher_handler", os.path.join(root, "event"))
    sys.modules["lark_oapi.event.dispatcher_handler"].EventDispatcherHandler = LiteDispatcher
    return True


class LiteDispatcher:
    """长连接收到事件时调的 `_do_without_validation`：和 lark-oapi 1.7.5 的 EventDispatcherHandler 一样的流程
    （解出事件类型 → 找处理器 → 按处理器的类型反序列化 → 调用；卡片回调的返回值回给飞书），
    只是处理器只能登记下面 3 种。"""

    def __init__(self, processors: dict[str, Any], callbacks: dict[str, Any]) -> None:
        self._processorMap = processors
        self._callback_processor_map = callbacks

    @staticmethod
    def builder(encrypt_key: str = "", verification_token: str = "") -> "LiteDispatcherBuilder":
        return LiteDispatcherBuilder()

    def _do_without_validation(self, payload: bytes) -> Any:
        from lark_oapi.core.const import UTF_8
        from lark_oapi.core.exception import EventException
        from lark_oapi.core.json import JSON
        from lark_oapi.core.utils import Strings
        from lark_oapi.event.context import EventContext

        pl = payload.decode(UTF_8)
        context = JSON.unmarshal(pl, EventContext)
        if Strings.is_not_empty(context.schema):
            context.schema = "p2"
            context.type = context.header.event_type
            context.token = context.header.token
        elif Strings.is_not_empty(context.uuid):
            context.schema = "p1"
            context.type = context.event.get("type")

        event_key = f"{context.schema}.{context.type}"
        if event_key in self._callback_processor_map:
            processor = self._callback_processor_map.get(event_key)
            if processor is None:
                raise EventException(f"callback processor not found, type: {context.type}")
            return processor.do(JSON.unmarshal(pl, processor.type()))
        processor = self._processorMap.get(event_key)
        if processor is None:
            raise EventException(f"processor not found, type: {context.type}")
        processor.do(JSON.unmarshal(pl, processor.type()))
        return None


class LiteDispatcherBuilder:
    def __init__(self) -> None:
        self._processors: dict[str, Any] = {}
        self._callbacks: dict[str, Any] = {}

    def _add(self, table: dict[str, Any], key: str, processor: Any) -> "LiteDispatcherBuilder":
        if key in table:
            from lark_oapi.core.exception import EventException
            raise EventException(f"processor already registered, type: {key}")
        table[key] = processor
        return self

    def register_p2_im_message_receive_v1(self, f: Callable[[Any], None]) -> "LiteDispatcherBuilder":
        from lark_oapi.api.im.v1.processor import P2ImMessageReceiveV1Processor
        return self._add(self._processors, "p2.im.message.receive_v1", P2ImMessageReceiveV1Processor(f))

    def register_p2_application_bot_menu_v6(self, f: Callable[[Any], None]) -> "LiteDispatcherBuilder":
        from lark_oapi.api.application.v6.processor import P2ApplicationBotMenuV6Processor
        return self._add(self._processors, "p2.application.bot.menu_v6", P2ApplicationBotMenuV6Processor(f))

    def register_p2_card_action_trigger(self, f: Callable[[Any], Any]) -> "LiteDispatcherBuilder":
        from lark_oapi.event.callback.processor import P2CardActionTriggerProcessor
        return self._add(self._callbacks, "p2.card.action.trigger", P2CardActionTriggerProcessor(f))

    def build(self) -> LiteDispatcher:
        return LiteDispatcher(self._processors, self._callbacks)


INSTALLED = _install()

# 空壳登记好之后才能导入这些（顺序要紧）
from lark_oapi.core.const import FEISHU_DOMAIN                                 # noqa: E402
from lark_oapi.core.enum import LogLevel                                        # noqa: E402
from lark_oapi.core.log import logger as _sdk_logger                            # noqa: E402
from lark_oapi.core.model import Config, RequestOption                          # noqa: E402


def im_client(app_id: str, domain: str = FEISHU_DOMAIN, log_level: LogLevel = LogLevel.ERROR) -> SimpleNamespace:
    """和 `lark.Client.builder().app_id(..).app_secret("unused").domain(..).enable_set_token(True)
    .log_level(..).build()` 一样的配置，但只建即时消息 v1：用法同 `client.im.v1.message.acreate(...)`。
    令牌由我们放在每次请求的 RequestOption 里（enable_set_token），SDK 自己不去取。"""
    from lark_oapi.api.im.v1.version import V1
    config = Config()
    config.app_id = app_id
    config.app_secret = "unused"
    config.domain = domain
    config.enable_set_token = True
    config.log_level = log_level
    _sdk_logger.setLevel(int(log_level.value))
    return SimpleNamespace(im=SimpleNamespace(v1=V1(config)))
