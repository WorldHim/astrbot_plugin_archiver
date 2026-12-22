"""AstrBot 指令入口（仅 OneBot v11 / aiocqhttp）。

v2 不注册任何合并转发输出；回执只有文本，语录调用只发已经固化的图片。
"""
from __future__ import annotations

import re

try:
    from astrbot.core.star.filter.command import GreedyStr
except ImportError:  # 测试桩或旧版框架
    GreedyStr = str  # type: ignore[misc,assignment]

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import ComponentType, Poke
from astrbot.api.star import Context, Star, register

from .constants import (
    PLATFORM_NAME,
    PLUGIN_NAME,
    PLUGIN_VERSION,
    DEFAULT_POKE_TRIGGER,
    DEFAULT_UPLOAD_PERMISSION,
)
from .service import ArchiveError, Service
from .search import SearchError


class PokeTriggerFilter(filter.CustomFilter):
    """只放行戳向 Bot 自身的 OneBot 戳一戳事件。"""

    def filter(self, event, cfg) -> bool:
        if not _is_onebot(event):
            return False
        own = str(event.get_self_id() or "").strip()
        for comp in event.get_messages() or []:
            if getattr(comp, "type", None) not in (ComponentType.Poke, "Poke"):
                continue
            target = ""
            getter = getattr(comp, "target_id", None)
            if callable(getter):
                try:
                    target = str(getter() or "").strip()
                except Exception:  # noqa: BLE001
                    target = ""
            if not target or (own and target == own):
                return True
        return False


def _is_onebot(event) -> bool:
    return str(getattr(event, "get_platform_name", lambda: "")() or "").strip().lower() == PLATFORM_NAME


@register(
    PLUGIN_NAME,
    "WorldHim",
    "OneBot v11 语录：收藏消息与合并转发到本地，普通消息发固化图片、新合并转发生成带头像长图、旧转发保持本地快照回放，支持本地及可选智能检索。",
    PLUGIN_VERSION,
)
class ArchiverPlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self._context = context
        self._config = config
        self._service = Service(context, config)
        from .web_api import register_web_apis

        register_web_apis(self._service)

    @staticmethod
    def _find_reply(event):
        for comp in event.get_messages() or []:
            if getattr(comp, "type", None) in (ComponentType.Reply, "Reply"):
                return comp
        return None

    @filter.command("保存", alias={"入典", "收录", "存档", "保存语录"})
    async def rudian(self, event: AstrMessageEvent):
        event.should_call_llm(True)
        if not _is_onebot(event):
            return
        try:
            if not await self._service.check_permission(
                event,
                self._service.cfg("upload_permission", DEFAULT_UPLOAD_PERMISSION),
            ):
                yield event.plain_result("你没有上传语录的权限。")
                return
            owner_arg = _owner_arg(event)
            result = await self._service.archive(event, owner_arg=owner_arg)
            if result.get("duplicate"):
                yield event.plain_result(
                    f"这条消息已经在语录库里啦~（编号：{result['code']}）"
                )
            else:
                # 回执只确认保存；预览图已经由 service 固化为单条图片消息发出。
                yield event.plain_result(
                    (
                        f"已收录，编号：{result['code']}（本会话语录库共 {result['count']} 条）。"
                        "之后用 /语录 调用只发这条存档。"
                    )
                    if result.get("preview_sent", True)
                    else (
                        f"已收录，编号：{result['code']}，但预览发送失败："
                        f"{result.get('preview_error', '')}。存档仍可稍后用 /语录 调用。"
                    )
                )
        except ArchiveError as exc:
            yield event.plain_result(f"收录失败：{exc}")
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[archiver] archive failed: {exc}", exc_info=True)
            yield event.plain_result("收录失败：无法保存这条消息，未生成可调用存档。")

    @filter.command("语录", alias={"随机语录", "来点典"})
    async def laidiandian(self, event: AstrMessageEvent, owner: GreedyStr):
        event.should_call_llm(True)
        if not _is_onebot(event):
            return
        try:
            text = str(owner or "").strip()
            if text:
                try:
                    record = self._service.quote_any(text, str(event.unified_msg_origin))
                except ArchiveError:
                    record = None
                if record is not None:
                    await self._service.send_archive(event, record)
                    return
                # 纯数字也可能是归属 QQ（QQ 号通常 5–11 位），不能因为“像编号”
                # 就直接报不存在；仅明确是带 a-f 的编号或完整 32 位编号时才提示。
                looks_like_code = bool(re.fullmatch(r"[0-9a-fA-F]{6,32}", text)) and (
                    len(text) == 32 or bool(re.search(r"[a-fA-F]", text))
                )
                if looks_like_code:
                    yield event.plain_result(f"没有找到编号为 {text} 的语录。")
                    return
            await self._service.random_send(event, text)
            # 成功由 OneBot 直接发出，不再产出框架结果，避免二发。
            return
        except ArchiveError as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[archiver] replay failed: {exc}", exc_info=True)
            yield event.plain_result("语录发送失败：没有发送其他替代内容，请稍后重试。")

    @filter.command("删除", alias={"删除语录", "删典"})
    async def shandian(self, event: AstrMessageEvent, code: GreedyStr):
        event.should_call_llm(True)
        if not _is_onebot(event):
            return
        try:
            message = await self._service.delete_request(event, str(code or "").strip())
            yield event.plain_result(message)
        except ArchiveError as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[archiver] delete failed: {exc}", exc_info=True)
            yield event.plain_result("删除失败，请稍后重试。")

    @filter.command("找", alias={"搜索语录", "查语录"})
    async def zhao(self, event: AstrMessageEvent, query: GreedyStr):
        event.should_call_llm(True)
        if not _is_onebot(event):
            return
        raw_query = str(query or "")
        try:
            result = await self._service.find(event, raw_query)
            yield event.plain_result(format_search(result, raw_query, self._service.tzname()))
        except SearchError as exc:
            yield event.plain_result(f"检索条件有误：{exc}")
        except ArchiveError as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[archiver] find failed: {exc}", exc_info=True)
            yield event.plain_result("检索失败，请稍后重试。")

    @filter.custom_filter(PokeTriggerFilter)
    async def chuo_yi_chuo(self, event: AstrMessageEvent):
        # 戳一戳不是对话内容：关闭功能时也不能落到默认 LLM 链路。
        event.should_call_llm(True)
        if not _is_onebot(event):
            return
        if not self._service.cfg_bool("poke_trigger", DEFAULT_POKE_TRIGGER):
            return
        try:
            await self._service.random_send(event)
            return
        except ArchiveError as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[archiver] poke failed: {exc}", exc_info=True)
            yield event.plain_result("语录发送失败：没有发送其他替代内容。")


def _owner_arg(event) -> str:
    """从消息文本里取显式归属参数；兼容斜杠与中文别名，不把别名当人名。"""
    getter = getattr(event, "get_message_str", None)
    text = str((getter() if callable(getter) else getattr(event, "message_str", "")) or "").strip()
    text = re.sub(r"^[/／]\s*", "", text)
    for alias in ("保存语录", "保存", "入典", "收录", "存档"):
        if text.startswith(alias):
            text = text[len(alias):].strip()
            break
    return text.lstrip("@").strip()


def format_search(result, raw_query: str = "", tzname: str = "Asia/Shanghai") -> str:
    """把检索结果排版成可复制编号的文本；多条时保留命中片段。"""
    if not result.items:
        tail = f"\n{result.note}" if result.note else ""
        return f"没有找到匹配的语录（第 {result.page} 页）。{tail}"
    lines: list[str] = []
    if getattr(result, "note", ""):
        lines.append(result.note)
    if result.degraded:
        lines.append("（已退回本地检索）")
    lines.append(f"找到 {result.total} 条，第 {result.page}/{result.pages} 页：")
    from datetime import datetime
    from zoneinfo import ZoneInfo
    try:
        tz = ZoneInfo(tzname)
    except Exception:  # noqa: BLE001
        tz = None
    for i, item in enumerate(result.items, 1):
        stamp = ""
        try:
            stamp = datetime.fromtimestamp(float(item["time"]), tz=tz).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError, OSError, OverflowError):
            stamp = ""
        header = f"{i}. {item['sender_name']}"
        if stamp:
            header += f" · {stamp}"
        if item.get("kind"):
            header += f" · {item['kind']}"
        lines.append(header)
        if item.get("snippet"):
            lines.append("   " + str(item["snippet"]))
        if item.get("smart_reason"):
            lines.append("   理由：" + str(item["smart_reason"]))
        if item.get("status") == "legacy":
            lines.append("   状态：旧存档未生成可发送内容，需要管理员重建")
        elif item.get("status") == "missing":
            lines.append("   状态：素材缺失，无法调用")
        lines.append(f"   /语录 {item['code']}")
    if result.page < result.pages and raw_query:
        next_query = re.sub(r"(?<!\S)--页\s+\S+", "", raw_query).strip()
        lines.append(f"下一页：/找 {next_query} --页 {result.page + 1}")
    return "\n".join(lines)
