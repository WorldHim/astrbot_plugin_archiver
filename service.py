"""v2 业务服务：归档、固化发送内容、调用、删除、检索。

发送只读本地已固化内容：普通消息与新式转发长图读 v2_release 的图片清单，
旧式转发读 v2_forward_release 的节点快照并从 v2/originals 取原件。发送时
不调用渲染器、不拉取图片、不引用原消息，也不退回文字。
"""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from pathlib import Path
from typing import Any

from astrbot.api import logger

from . import docutil
from .constants import (
    DEFAULT_DELETE_PERMISSION,
    DEFAULT_LLM_SEARCH_ENABLED,
    DEFAULT_OWNER_DELETE,
    DEFAULT_POKE_TRIGGER,
    DEFAULT_SEARCH_PAGE_SIZE,
    DEFAULT_TIMEZONE,
    DEFAULT_UPLOAD_PERMISSION,
    PLACEHOLDER_CHAT_RECORD,
    PLACEHOLDER_FORWARD,
    PLATFORM_NAME,
)
from .content import DocumentError, ParsedMessage, extract_message
from .avatars import fetch_avatars
from .forward import (
    ForwardPayloadError, apply_info_sender, build_forward_release,
    normalize_forward_message, payload_images, to_onebot_messages,
)
from .models import Quote
from .onebot import OneBotClient, OneBotError
from .render import (
    RenderError, RenderLimitError, document_images, is_pure_image_message,
    probe_image, render_archive,
)
from .search import (
    SearchError, SearchQuery, SearchResult, SmartUnavailable, parse_query,
    search_local, smart_search,
)
from .v2_store import ArchiveRecord, V2Store


class ArchiveError(RuntimeError):
    """给用户看的可解释失败。不会产生可调用存档。"""


class Service:
    def __init__(self, context, config=None, storage: V2Store | None = None):
        self.context = context
        self.config = config
        self.storage = storage or V2Store("astrbot_plugin_archiver")
        self.onebot = OneBotClient()

    # ---------- 配置 ----------

    def cfg(self, key: str, default: Any) -> Any:
        if self.config is None:
            return default
        try:
            value = self.config.get(key, default)
        except Exception:  # noqa: BLE001
            return default
        return default if value is None else value

    def cfg_bool(self, key: str, default: bool) -> bool:
        value = self.cfg(key, default)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def cfg_int(self, key: str, default: int, minimum: int = 0, maximum: int = 100000) -> int:
        try:
            value = int(self.cfg(key, default))
        except (TypeError, ValueError):
            return default
        return min(max(value, minimum), maximum)

    def page_size(self) -> int:
        return self.cfg_int("search_page_size", DEFAULT_SEARCH_PAGE_SIZE, 1, 20)

    def tzname(self) -> str:
        return str(self.cfg("timezone", DEFAULT_TIMEZONE) or DEFAULT_TIMEZONE)

    def enforce_platform(self, event: Any) -> None:
        if str(getattr(event, "get_platform_name", lambda: "")() or "").strip().lower() != PLATFORM_NAME:
            raise ArchiveError("此插件仅支持 OneBot v11（aiocqhttp）平台。")

    # ---------- 权限 ----------

    async def is_admin(self, event: Any) -> bool:
        try:
            return bool(event.is_admin())
        except Exception:  # noqa: BLE001
            return False

    async def check_permission(self, event: Any, level: str) -> bool:
        level = str(level or "").strip().replace(" ", "")
        lowered = level.lower()
        if level in {"群员", "普通成员"} or lowered == "member":
            return True
        is_admin = await self.is_admin(event)
        if lowered in {"bot管理员", "botadmin", "bot_admin"}:
            return is_admin
        group_id = ""
        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:  # noqa: BLE001
            group_id = ""
        if not group_id:
            return is_admin
        is_owner = is_group_admin = False
        try:
            group = await event.get_group()
        except Exception as exc:  # noqa: BLE001
            logger.info(f"[archiver] Failed to query group info: {exc}")
            group = None
        if group is not None:
            sender = str(event.get_sender_id() or "").strip()
            owner = str(getattr(group, "group_owner", "") or "").strip()
            admins = [str(i).strip() for i in (getattr(group, "group_admins", None) or [])]
            is_owner = bool(owner and sender == owner)
            is_group_admin = sender in admins
        if level in {"群主"} or lowered == "owner":
            return is_owner or is_admin
        return is_group_admin or is_owner or is_admin

    # ---------- 引用与归属 ----------

    @staticmethod
    def _reply_id(event: Any) -> str:
        from astrbot.api.message_components import ComponentType

        for comp in event.get_messages() or []:
            if getattr(comp, "type", None) == ComponentType.Reply:
                return str(getattr(comp, "id", "") or "").strip()
        return ""

    def resolve_owner_target(self, event: Any, owner: str = "") -> tuple[str, str]:
        from astrbot.api.message_components import ComponentType

        own_id = str(event.get_self_id() or "").strip()
        for comp in event.get_messages() or []:
            if getattr(comp, "type", None) == ComponentType.At:
                qq = str(getattr(comp, "qq", "") or "").strip()
                if qq and qq != own_id:
                    return qq, str(getattr(comp, "name", "") or "").strip()
        target = str(owner or "").strip()
        return ("", target) if target else ("", "")

    # ---------- 归档 ----------

    async def archive(self, event: Any, *, owner_arg: str = "") -> dict[str, Any]:
        """解析被回复的 OneBot 消息，固化发送内容（普通消息图片 / 新转发长图 / 旧式转发快照），并发送同一份预览。"""
        self.enforce_platform(event)
        reply_id = self._reply_id(event)
        if not reply_id:
            raise ArchiveError("请回复一条消息并发送 /保存。")
        try:
            kind, session_id = OneBotClient.session(event)
        except OneBotError as exc:
            raise ArchiveError(f"无法识别当前会话：{exc}") from exc
        umo = str(event.unified_msg_origin)
        existing = self.storage.find_archive_by_message(umo, reply_id)
        if existing is not None:
            if existing.status == "legacy":
                raise ArchiveError(
                    "这条消息已有旧版存档，尚未生成可发送内容；请管理员在管理页重建该条，或先删除旧存档后再保存。"
                )
            return {
                "duplicate": True, "id": existing.id, "code": existing.id[:8],
                "count": self.storage.session_count(umo),
            }
        try:
            raw = await OneBotClient.fetch_message(event, reply_id)
            parsed = await extract_message(
                raw,
                fetch_image=lambda data: self.onebot.fetch_image(event, {"type": "image", "data": data}),
                fetch_forward=lambda fid: self.onebot.fetch_forward(event, fid),
                probe=probe_image,
            )
        except OneBotError as exc:
            raise ArchiveError(f"读取原消息失败：{exc}") from exc
        except DocumentError as exc:
            raise ArchiveError(str(exc)) from exc
        doc = parsed.doc
        doc = normalize_forward_message(doc) or doc
        raw_sender = raw.get("sender") if isinstance(raw.get("sender"), dict) else {}
        owner_id = str(raw_sender.get("user_id") or doc.get("sender", {}).get("id") or "").strip()
        owner_name = str(raw_sender.get("card") or raw_sender.get("nickname") or doc.get("sender", {}).get("name") or "").strip()
        if kind_of_forward(doc):
            # 默认归属：转发最后一条子消息的发送者
            if doc.get("children"):
                last = doc["children"][-1]
                s = last.get("sender") if isinstance(last, dict) else {}
                last_id = str((s or {}).get("id") or "").strip()
                if last_id:
                    owner_id = last_id
                    owner_name = str((s or {}).get("name") or last_id).strip()
        at_id, at_name = self.resolve_owner_target(event, owner_arg)
        if at_id:
            owner_id, owner_name = at_id, at_name or at_id

        # 未渲染类型（语音/视频/文件等）与空消息已由解析器记录为显式占位块，
        # 可以正常排成带占位说明的存档图；只有文档里完全没有可绘制块时才拒绝。
        if not docutil.segments(doc):
            raise ArchiveError("被回复的消息没有可保存的内容。")

        # 固化发送产物：新保存的转发生成带头像的归档长图（图片取本地原件），
        # 纯图片普通消息直接指向已校验原图，其余普通消息排成一张长图。
        doc = dict(doc)
        doc["id"] = uuid.uuid4().hex
        release: list[str]
        forward_payload: dict[str, Any] | None = None
        if kind_of_forward(doc):
            # 新保存的合并转发生成带头像的归档长图；旧快照转发仍按原方式发送。
            missing = [d for d in document_images(doc) if d not in parsed.images]
            if missing:
                raise ArchiveError("合并转发里的图片原件缺失，未保存。")
            avatars = await fetch_avatars(doc)
            try:
                result = render_archive(
                    doc, parsed.images, avatars=avatars, tzname=self.tzname()
                )
            except RenderLimitError as exc:
                raise ArchiveError(str(exc)) from exc
            except RenderError as exc:
                raise ArchiveError(f"生成存档图片失败：{exc}") from exc
            rendered_digest = self.storage.save_rendered(result)
            release = [rendered_digest]
            forward_payload = None
        elif is_pure_image_message(doc):
            release = [b["resource"] for b in doc.get("content") or [] if b.get("type") == "image"]
            rendered_digest = ""
        else:
            try:
                result = render_archive(doc, parsed.images, tzname=self.tzname())
            except RenderLimitError as exc:
                raise ArchiveError(str(exc)) from exc
            except RenderError as exc:
                raise ArchiveError(f"生成存档图片失败：{exc}") from exc
            rendered_digest = self.storage.save_rendered(result)
            release = [rendered_digest]

        now = time.time()
        message_ts = int(doc.get("timestamp") or 0)
        quote = Quote(
            id=doc["id"], session=umo, message_id=reply_id,
            sender_id=owner_id, sender_name=owner_name or owner_id or "未知用户",
            text=_legacy_text(doc), images=[
                {"path": f"v2/originals/{digest}.{info.ext}", "url": ""}
                for digest, info in parsed.infos.items()
            ], forward_nodes=_legacy_nodes(doc, parsed.infos),
            archived_by=str(event.get_sender_id() or ""),
            archived_by_name=str(event.get_sender_name() or ""),
            archived_at_ts=now,
        )
        # 旧版占位符文字不参与检索；文档才是真实内容来源。
        quote.text = _legacy_text(doc)
        try:
            self.storage.save_archive(
                quote, doc, parsed.images, parsed.infos, release,
                forward_payload=forward_payload,
            )
        except Exception:
            if rendered_digest:
                self.storage.discard_unreferenced(rendered_digest)
            raise
        session_count = self.storage.session_count(umo)
        # 保存限制：仅在配置的会话上限为正值时，按原行为淘汰最旧。
        limit = self.cfg_int("session_quote_limit", 0, 0)
        if limit > 0:
            # 在写入同一事务内淘汰旧记录，避免短暂超出上限；按收录顺序。
            self._trim_session_limit(umo, limit)
            session_count = self.storage.session_count(umo)
        # 归档回执是本条存档的唯一一次预览发送；与 /语录 使用完全相同的持久清单。
        # 发送失败不会改写已保存的存档，但必须让调用方知道没有预览图。
        preview_sent = True
        preview_error = ""
        try:
            sent_id = await self.send_archive(event, self.storage.get_archive(doc["id"]))
            self.storage.record_sent_message(umo, sent_id, doc["id"])
        except Exception as exc:  # noqa: BLE001
            preview_sent = False
            preview_error = str(exc)
            logger.warning(f"[archiver] archive saved but preview send failed: {exc}")
        return {
            "duplicate": False, "id": doc["id"], "code": doc["id"][:8],
            "count": session_count,
            "kind": "forward" if kind_of_forward(doc) else "message",
            "preview_sent": preview_sent, "preview_error": preview_error,
        }

    def _trim_session_limit(self, umo: str, limit: int) -> None:
        """淘汰超过上限的最旧语录；资源只按引用释放。"""
        with self.storage._db() as conn:  # noqa: SLF001
            rows = conn.execute(
                "SELECT rowid,id FROM v2_archives WHERE session=?"
                " ORDER BY rowid DESC LIMIT -1 OFFSET ?", (umo, limit),
            ).fetchall()
        for row in reversed(rows):
            self.storage.delete_archive(str(row["id"]))

    # ---------- 解析/发送 ----------

    def resolve_code(self, code: str, session: str | None = None) -> ArchiveRecord:
        try:
            rid = self.storage.resolve_id_prefix(code, session)
        except ValueError as exc:
            raise ArchiveError(str(exc)) from exc
        if rid is None:
            raise ArchiveError(f"没有找到编号为 {code} 的语录。")
        record = self.storage.get_archive(rid)
        if record is None:
            raise ArchiveError(f"没有找到编号为 {code} 的语录。")
        return record

    def quote_any(self, code: str, session: str | None = None) -> ArchiveRecord:
        """按编号调用语录：当前会话精确匹配优先，其次允许旧版式的全库唯一前缀。

        这只处理“按编号调用”，不用于检索；检索 --全库 仍要求管理员。
        """
        try:
            rid = self.storage.resolve_id_prefix(code, session)
        except ValueError as exc:
            raise ArchiveError(str(exc)) from exc
        if rid is None and session:
            try:
                rid = self.storage.resolve_id_prefix(code, None)
            except ValueError as exc:
                raise ArchiveError(str(exc)) from exc
        if rid is None:
            raise ArchiveError(f"没有找到编号为 {code} 的语录。")
        record = self.storage.get_archive(rid)
        if record is None:
            raise ArchiveError(f"没有找到编号为 {code} 的语录。")
        return record

    def usable_paths(self, record: ArchiveRecord) -> list[Path]:
        if record.status == "missing":
            raise ArchiveError(record.error or "该旧存档缺少素材，无法发送图片。")
        if record.status == "legacy":
            raise ArchiveError("这是旧存档，尚未生成发送图片。请管理员在管理页重建该条；本次没有发送其他内容。")
        if record.status != "ready":
            raise ArchiveError(record.error or "该存档状态不可用。")
        try:
            paths = self.storage.release_paths(record.id)
        except FileNotFoundError as exc:
            raise ArchiveError("该存档的图片文件缺失，无法发送。") from exc
        if not paths:
            raise ArchiveError("该存档没有可发送的图片。")
        return paths

    async def send_archive(self, event: Any, record: ArchiveRecord) -> str:
        self.enforce_platform(event)
        if record.status == "missing":
            raise ArchiveError(record.error or "该旧存档缺少素材，无法发送。")
        if record.status == "legacy":
            raise ArchiveError(
                "这是旧存档，尚未生成可发送内容。请管理员在管理页重建该条；本次没有发送其他内容。"
            )
        if record.status != "ready":
            raise ArchiveError(record.error or "该存档状态不可用。")
        if kind_of_forward(record.doc):
            # 旧式转发存档有冻结快照：只读本地快照与本地原件，不访问原消息/远端地址。
            payload = self.storage.get_forward_release(record.id)
            if payload is not None:
                try:
                    original = self.storage.archive_resources(record.id)
                except FileNotFoundError as exc:
                    raise ArchiveError("该转发存档的图片原件缺失，无法发送。") from exc
                needed = payload_images(payload)
                images = {d: original[d] for d in needed if d in original}
                try:
                    messages = to_onebot_messages(payload, images)
                except ForwardPayloadError as exc:
                    raise ArchiveError(str(exc)) from exc
                messages = apply_info_sender(messages, str(event.get_self_id() or ""))
                try:
                    sent_id = await self.onebot.send_forward(event, messages)
                except OneBotError as exc:
                    raise ArchiveError(str(exc)) from exc
                self.storage.record_sent_message(str(event.unified_msg_origin), sent_id, record.id)
                return sent_id
            # 没有转发快照的新式转发存档：发送保存时固化的带头像长图。
        paths = self.usable_paths(record)
        try:
            sent_id = await self.onebot.send_images(event, [str(p) for p in paths])
        except OneBotError as exc:
            raise ArchiveError(str(exc)) from exc
        self.storage.record_sent_message(str(event.unified_msg_origin), sent_id, record.id)
        return sent_id

    def _load_random(self, event: Any, owner: str = "") -> ArchiveRecord | None:
        umo = str(event.unified_msg_origin)
        owner_id, owner_name = self.resolve_owner_target(event, owner)
        want_owner = bool(owner_id or owner_name)
        hits = self.storage.search_rows(
            umo, terms=[], person_text="" if (owner_id or owner_name.isdigit()) else owner_name,
            person_ids=[owner_id] if owner_id else [], start_ts=None, end_ts=None,
            has_image=None, limit=None,
        )

        def matches(hit: Any) -> bool:
            if owner_id:
                return owner_id in hit.people_ids
            if owner_name:
                return any(owner_name in n for n in hit.people_names)
            return True

        if want_owner:
            # 归属以保存的 sender_* 为准（可被 /保存 @人 覆盖），不是原消息作者。
            def owner_ok(hit: Any, name: str, pid: str) -> bool:
                own = self.storage.owner_of(hit.archive_id)
                if pid:
                    return own.get("id") == pid
                if name.isdigit() and own.get("id") == name:
                    return True
                return name in own.get("name", "")
            hits = [h for h in hits if owner_ok(h, owner_name, owner_id)]
        # 既有语义：仅当前会话（或指定归属人）没有结果时，才按配置跨会话补选。
        if not hits and self.cfg_bool("fallback_global", False):
            hits = self.storage.search_rows(
                None, terms=[], person_text="" if (owner_id or owner_name.isdigit()) else owner_name,
                person_ids=[owner_id] if owner_id else [], start_ts=None, end_ts=None,
                has_image=None,
            )
            if want_owner:
                hits = [h for h in hits if owner_ok(h, owner_name, owner_id)]
        if not hits:
            return None
        import random
        # 优先已可用存档；只有旧存档可用时如实报不可发送。
        ready = [h for h in hits if h.status == "ready"]
        pick = random.choice(ready or hits)
        return self.storage.get_archive(pick.archive_id)

    async def random_send(self, event: Any, owner: str = "") -> ArchiveRecord:
        self.enforce_platform(event)
        record = self._load_random(event, owner)
        if record is None:
            owner_id, owner_name = self.resolve_owner_target(event, owner)
            if owner_id or owner_name:
                raise ArchiveError(f"语录库里还没有「{owner_id or owner_name}」的可用语录。")
            raise ArchiveError("语录库还是空的，回复一条消息发送 /保存 收录第一条语录吧！")
        await self.send_archive(event, record)
        return record

    # ---------- 删除 ----------

    async def delete_request(self, event: Any, code: str = "") -> str:
        self.enforce_platform(event)
        code = str(code or "").strip()
        level_ok = await self.is_admin(event) or await self.check_permission(
            event, self.cfg("delete_permission", DEFAULT_DELETE_PERMISSION)
        )
        owner_delete = self.cfg_bool("owner_delete", DEFAULT_OWNER_DELETE)
        if not level_ok and not owner_delete:
            raise ArchiveError("你没有删除语录的权限。")
        record = None
        if code:
            record = self.resolve_code(code)
        else:
            reply_id = self._reply_id(event)
            if not reply_id:
                raise ArchiveError("请回复一条语录图片或原消息发送 /删除，或使用 /删除 <编号>。")
            umo = str(event.unified_msg_origin)
            qid = self.storage.find_quote_id_by_sent_message(umo, reply_id)
            if qid:
                record = self.storage.get_archive(qid)
            if record is None:
                record = self.storage.find_archive_by_message(umo, reply_id)
            if record is None:
                # 回复的是归档预览图：预览文字里带编号，但适配器可能不把图片文字回填；
                # 因此仅做映射与编号文本解析，不再调用旧转发接口。
                text = self._reply_text(event)
                m = re.search(r"编号[:：]\s*([0-9a-fA-F]{6,32})", text)
                if m:
                    try:
                        rid = self.storage.resolve_id_prefix(m.group(1).lower())
                    except ValueError:
                        rid = None
                    record = self.storage.get_archive(rid) if rid else None
        if record is None:
            raise ArchiveError("没有找到对应的语录。")
        if not level_ok:
            sender = str(event.get_sender_id() or "").strip()
            owner_id = str(self.storage.owner_of(record.id).get("id") or "").strip()
            if not sender or owner_id != sender:
                raise ArchiveError("你只能删除归属为自己的语录。")
        self.storage.delete_archive(record.id)
        return f"已删除「{docutil.title(record.doc)[0]}」的语录（编号：{record.id[:8]}）。"

    @staticmethod
    def _reply_text(event: Any) -> str:
        from astrbot.api.message_components import ComponentType

        for comp in event.get_messages() or []:
            if getattr(comp, "type", None) == ComponentType.Reply:
                return str(getattr(comp, "message_str", "") or "")
        return ""

    # ---------- 检索 ----------

    async def find(self, event: Any, raw: str) -> SearchResult:
        self.enforce_platform(event)
        query = parse_query(raw)
        if query.global_scope and not await self.is_admin(event):
            raise ArchiveError("--全库 仅管理员可用。")
        session = str(event.unified_msg_origin)
        if query.smart:
            enabled = self.cfg_bool("llm_search_enabled", DEFAULT_LLM_SEARCH_ENABLED)
            if not enabled:
                raise ArchiveError("智能检索未启用；本次未调用模型，可直接使用关键词检索。")
            try:
                return await smart_search(
                    self.storage, self.context, self.config, event,
                    session=session, query=query, tzname=self.tzname(),
                    page_size=self.page_size(),
                )
            except SmartUnavailable as exc:
                local = search_local(
                    self.storage, session=session, query=SearchQuery(
                        terms=query.terms, person=query.person, archived_by=query.archived_by,
                        start=query.start, end=query.end, has_image=query.has_image,
                        page=query.page, global_scope=query.global_scope, raw=query.raw,
                    ), tzname=self.tzname(), page_size=self.page_size(),
                )
                local.degraded = True
                local.note = f"智能检索不可用（{exc}），以下是本地检索结果。"
                return local
        result = search_local(
            self.storage, session=session, query=query,
            tzname=self.tzname(), page_size=self.page_size(),
        )
        # 仅当会话为空库且配置允许时回退全库；这与显式 --全库 一致由配置控制。
        if result.total == 0 and self.cfg_bool("fallback_global", False):
            fallback_query = SearchQuery(
                terms=query.terms, person=query.person, archived_by=query.archived_by,
                start=query.start, end=query.end, has_image=query.has_image,
                page=query.page, global_scope=True, raw=query.raw,
            )
            if not await self.is_admin(event):
                raise ArchiveError("--全库 仅管理员可用。")
            result = search_local(
                self.storage, session=session, query=fallback_query,
                tzname=self.tzname(), page_size=self.page_size(),
            )
        return result

    # ---------- 重建旧存档 ----------

    async def rebuild_legacy(self, archive_id: str) -> ArchiveRecord:
        record = self.storage.get_archive(archive_id)
        if record is None:
            raise ArchiveError("没有找到该存档。")
        if record.status == "ready":
            return record
        if record.status == "missing":
            raise ArchiveError(record.error or "旧存档缺少素材，无法重建。")
        try:
            if kind_of_forward(record.doc):
                payload = build_forward_release(record.doc)
                try:
                    ok = self.storage.mark_forward_materialized(archive_id, payload)
                except RuntimeError as exc:
                    raise ArchiveError(f"旧转发存档无法重建：{exc}") from exc
                if not ok:
                    raise ArchiveError("旧存档状态已变化，请刷新后重试。")
            elif is_pure_image_message(record.doc):
                release = [
                    b["resource"] for b in record.doc.get("content") or []
                    if b.get("type") == "image" and b.get("resource")
                ]
                if not self.storage.mark_legacy_direct(archive_id, release):
                    raise ArchiveError("旧存档状态已变化，请刷新后重试。")
            else:
                images = self.storage.archive_resources(archive_id)
                doc = dict(record.doc)
                doc["id"] = record.id
                doc["archive_time"] = int(record.created_at or 0)
                result = render_archive(doc, images, tzname=self.tzname())
                if not self.storage.mark_materialized(archive_id, result):
                    raise ArchiveError("旧存档状态已变化，请刷新后重试。")
        except (RenderError, FileNotFoundError) as exc:
            raise ArchiveError(f"旧存档无法生成图片：{exc}") from exc
        updated = self.storage.get_archive(archive_id)
        if updated is None:
            raise ArchiveError("没有找到该存档。")
        return updated


def kind_of_forward(doc: dict) -> bool:
    return str(doc.get("kind") or "message") == "forward"




def _legacy_text(doc: dict) -> str:
    """只为旧管理页/迁移兼容拼可读文字；v2 发送路径不依赖它。"""
    if kind_of_forward(doc):
        return PLACEHOLDER_CHAT_RECORD
    parts: list[str] = []
    for kind, block in docutil.segments(doc, include_forwards=False):
        if kind == "text":
            parts.append(str(block.get("text") or ""))
        elif kind == "mention":
            parts.append("@" + str(block.get("name") or block.get("id") or ""))
        elif kind == "placeholder":
            parts.append(str(block.get("label") or ""))
        elif kind == "image":
            parts.append("[图片]")
    return "".join(parts).strip()


def _legacy_nodes(doc: dict, infos: dict[str, Any]) -> list[dict[str, Any]]:
    if not kind_of_forward(doc):
        return []
    nodes: list[dict[str, Any]] = []
    for child in doc.get("children") or []:
        if not isinstance(child, dict):
            continue
        text_parts: list[str] = []
        images: list[dict[str, str]] = []
        for block in child.get("content") or []:
            if not isinstance(block, dict):
                continue
            t = block.get("type")
            if t == "text":
                text_parts.append(str(block.get("text") or ""))
            elif t == "mention":
                text_parts.append("@" + str(block.get("name") or block.get("id") or ""))
            elif t == "placeholder":
                text_parts.append(str(block.get("label") or ""))
            elif t == "image":
                digest = str(block.get("resource") or "")
                info = infos.get(digest)
                if info is not None:
                    images.append({
                        "path": f"v2/originals/{digest}.{info.ext}", "url": "",
                    })
        sender = child.get("sender") or {}
        nodes.append({
            "sender_id": str(sender.get("id") or ""),
            "sender_name": str(sender.get("name") or "未知用户"),
            "text": "".join(text_parts).strip(),
            "images": images,
            "time": float(child.get("timestamp") or 0),
        })
    # v1 以“收录人/收录时间/编号”信息节点收尾；保留该字段供旧面板/导出识别。
    nodes.append({
        "sender_id": "", "sender_name": "语录档案", "text": f"编号：{doc.get('id', '')[:8]}",
        "images": [], "time": 0.0,
    })
    return nodes
