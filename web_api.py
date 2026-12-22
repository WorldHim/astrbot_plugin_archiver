"""v2 管理面板 REST API。

列表、详情与图片都基于 v2 固化的记录；旧存档如实显示状态，不将远程引用冒充
本地图片。管理页和聊天检索共用同一份会话/筛选语义，不再返回转发原文。
"""
from __future__ import annotations

import base64
import uuid
from datetime import date
from typing import Any

from astrbot.api import logger
from astrbot.api.web import request

from .constants import PLUGIN_NAME
from .docutil import snippet, text_blocks, title
from .models import Quote
from .search import SearchError, SearchQuery, search_local
from .service import ArchiveError, Service

DEFAULT_PAGE_SIZE = 20


def register_web_apis(service: Service) -> None:
    api = QuoteWebApi(service)
    prefix = f"/{PLUGIN_NAME}/api"
    context = service.context
    context.register_web_api(
        f"{prefix}/quotes", api.list_quotes, ["GET"], "分页查询语录(本地检索/会话筛选)"
    )
    context.register_web_api(
        f"{prefix}/sessions", api.list_sessions, ["GET"], "查询会话统计"
    )
    context.register_web_api(
        f"{prefix}/image", api.get_image, ["GET"], "获取固化后的存档图片(base64)"
    )
    context.register_web_api(
        f"{prefix}/quote_detail", api.get_quote_detail, ["GET"], "获取存档素材与状态详情"
    )
    context.register_web_api(
        f"{prefix}/quotes/rebuild", api.rebuild, ["POST"], "为旧存档生成发送图片"
    )
    context.register_web_api(
        f"{prefix}/quotes/delete", api.delete_quote, ["POST"], "删除指定语录"
    )
    context.register_web_api(
        f"{prefix}/quotes/batch_delete", api.batch_delete_quotes, ["POST"], "批量删除选中的语录"
    )
    context.register_web_api(
        f"{prefix}/quotes/import", api.import_quotes, ["POST"], "批量导入旧版语录(管理查看，不直接可发送)"
    )


def _ok(data) -> dict:
    return {"status": "ok", "data": data}


def _err(message: str) -> dict:
    return {"status": "error", "message": message}


def _forward_count(doc: dict, payload: dict | None) -> int:
    """合并转发可发送的子消息条数（不含末尾信息节点）。"""
    if payload is not None:
        return max(0, len(payload.get("messages") or []) - 1)
    return len(doc.get("children") or [])


def _transport(storage, rec) -> tuple[str, dict | None, bool]:
    """按实际固化产物返回 (发送方式, 转发快照, 是否文档类型为转发)。

    有冻结快照的旧式转发发合并转发；新保存的转发只固化了带头像长图，
    发送方式是图片。legacy 转发仍按合并转发展示（等待重建）。
    """
    is_forward = str(rec.doc.get("kind") or "message") == "forward"
    payload = storage.get_forward_release(rec.id) if is_forward else None
    forward_transport = is_forward and (payload is not None or rec.status == "legacy")
    return ("forward" if forward_transport else "image"), payload, is_forward


class QuoteWebApi:
    def __init__(self, service: Service):
        self.service = service
        self.storage = service.storage

    async def list_quotes(self, **_kwargs) -> dict:
        try:
            q = request.query
            session = str(q.get("session", "") or "").strip() or None
            keyword = str(q.get("keyword", "") or "").strip()
            start = str(q.get("start", "") or "").strip()
            end = str(q.get("end", "") or "").strip()
            person = str(q.get("person", "") or "").strip()
            has_image = str(q.get("has_image", "") or "").strip().lower()
            search_query = SearchQuery(
                terms=[t for t in keyword.split() if t],
                person=person,
                start=_maybe_date(start), end=_maybe_date(end),
                has_image=True if has_image in {"1", "true", "yes"} else
                False if has_image in {"0", "false", "no"} else None,
                page=int(q.get("page", 1) or 1), global_scope=not bool(session),
            )
            result = search_local(
                self.storage, session=session or "",
                query=search_query,
                tzname=self.service.tzname(), page_size=int(q.get("page_size", DEFAULT_PAGE_SIZE) or DEFAULT_PAGE_SIZE),
            )
            quotes = [self._row(r) for r in result.items]
            return _ok({"quotes": quotes, "total": result.total, "page": result.page, "pages": result.pages})
        except (SearchError, ValueError) as exc:
            return _err(f"查询条件有误：{exc}")
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[archiver] webui list failed: {exc}")
            return _err(f"查询语录失败：{exc}")

    async def list_sessions(self, **_kwargs) -> dict:
        try:
            return _ok({"sessions": self.storage.list_sessions()})
        except Exception as exc:  # noqa: BLE001
            return _err(f"查询会话失败：{exc}")

    async def get_quote_detail(self, **_kwargs) -> dict:
        try:
            q = request.query
            aid = str(q.get("quote_id", "") or "").strip()
            if not aid:
                return _err("缺少语录编号(quote_id)")
            rec = self._locate(aid, str(q.get("session", "") or ""))
            if rec is None:
                return _err("没有找到该语录，请刷新后重试")
            name, kind = title(rec.doc)
            sender = rec.doc.get("sender") or {}
            transport, payload, forward = _transport(self.storage, rec)
            forward = transport == "forward"
            release_count = len(self.storage.release(rec.id)) if not forward else 0
            return _ok({
                "id": rec.id, "code": rec.id[:8], "session": rec.session,
                "status": rec.status, "error": rec.error,
                "sender_name": sender.get("name") or name,
                "sender_id": str(sender.get("id") or ""),
                "kind": kind, "pristine": rec.pristine,
                "text": "\n".join(text_blocks(rec.doc, include_placeholders=True)),
                "transport": transport,
                "forward_count": _forward_count(rec.doc, payload) if forward else 0,
                "preview_count": 0 if forward else release_count,
                "has_release": bool(payload) if forward else bool(release_count),
            })
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[archiver] webui detail failed: {exc}")
            return _err(f"获取详情失败：{exc}")

    async def get_image(self, **_kwargs) -> dict:
        try:
            q = request.query
            aid = str(q.get("quote_id", "") or "").strip()
            index = int(q.get("index", 0) or 0)
            if not aid:
                return _err("缺少语录编号(quote_id)")
            rec = self._locate(aid, str(q.get("session", "") or ""))
            if rec is None:
                return _err("没有找到该语录，请刷新后重试")
            # 管理页显式请求预览图；仍以合并转发发送的存档没有图片清单。
            transport, _payload, _forward = _transport(self.storage, rec)
            if transport == "forward":
                return _err("合并转发存档以合并转发发送，没有图片预览。")
            paths = self.storage.release_paths(rec.id)
            if index < 0 or index >= len(paths):
                return _err("图片序号超出范围")
            path = paths[index]
            data = path.read_bytes()
            mime = "image/png" if path.suffix.lower() == ".png" else "application/octet-stream"
            if path.suffix.lower() in {".jpg", ".jpeg"}:
                mime = "image/jpeg"
            elif path.suffix.lower() == ".webp":
                mime = "image/webp"
            elif path.suffix.lower() == ".gif":
                mime = "image/gif"
            elif path.suffix.lower() == ".bmp":
                mime = "image/bmp"
            return _ok({"mime": mime, "b64": base64.b64encode(data).decode("ascii")})
        except (ArchiveError, FileNotFoundError) as exc:
            return _err(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[archiver] webui image failed: {exc}")
            return _err(f"获取图片失败：{exc}")

    async def rebuild(self, **_kwargs) -> dict:
        try:
            body = await request.json(default={})
            if not isinstance(body, dict):
                return _err("请求体格式错误")
            aid = str(body.get("id") or "").strip()
            if not aid:
                return _err("缺少语录编号(id)")
            record = await self.service.rebuild_legacy(aid)
            return _ok({"id": record.id, "status": record.status})
        except ArchiveError as exc:
            return _err(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[archiver] webui rebuild failed: {exc}")
            return _err(f"重建失败：{exc}")

    async def delete_quote(self, **_kwargs) -> dict:
        try:
            body = await request.json(default={})
            if not isinstance(body, dict):
                return _err("请求体格式错误，应为 JSON 对象")
            aid = str(body.get("id") or "").strip()
            if not aid:
                return _err("缺少语录编号(id)")
            rec = self._locate(aid, str(body.get("session") or ""))
            if rec is None:
                return _err("没有找到该语录，请刷新后重试")
            self.storage.delete_archive(rec.id)
            return _ok({"deleted": rec.id})
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[archiver] webui delete failed: {exc}")
            return _err(f"删除语录失败：{exc}")

    async def batch_delete_quotes(self, **_kwargs) -> dict:
        try:
            body = await request.json(default={})
            if not isinstance(body, dict):
                return _err("请求体格式错误，应为 JSON 对象")
            items = body.get("items")
            if not isinstance(items, list) or not items:
                return _err("没有选中要删除的语录")
            deleted, failed = [], []
            for item in items:
                if not isinstance(item, dict) or not str(item.get("id") or "").strip():
                    failed.append({"item": item, "reason": "缺少语录编号"})
                    continue
                aid = str(item["id"]).strip()
                rec = self._locate(aid, str(item.get("session") or ""))
                if rec is None:
                    failed.append({"id": aid, "reason": "没有找到该语录"})
                    continue
                self.storage.delete_archive(rec.id)
                deleted.append(rec.id)
            return _ok({"deleted": deleted, "failed": failed})
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[archiver] webui batch delete failed: {exc}")
            return _err(f"批量删除语录失败：{exc}")

    async def import_quotes(self, **_kwargs) -> dict:
        """导入旧版 JSON 供浏览/搜索；素材在本机可用时属于可重建的旧存档。"""
        try:
            body = await request.json(default={})
            if not isinstance(body, dict):
                return _err("请求体格式错误，应为 JSON 对象")
            raw = body.get("quotes", body)
            items = self._parse_import(raw)
            if not items:
                return _err("没有解析到有效的语录数据")
            added = skipped = 0
            with self.storage._db() as conn:  # noqa: SLF001
                for quote in items:
                    if conn.execute(
                        "SELECT 1 FROM v2_archives WHERE id=?", (quote.id,)
                    ).fetchone():
                        skipped += 1
                        continue
                    self.storage._import_legacy_quote(conn, quote)  # noqa: SLF001
                    added += 1
            return _ok({"added": added, "skipped": skipped})
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[archiver] webui import failed: {exc}")
            return _err(f"导入失败：{exc}")

    # ---------- helpers ----------

    def _locate(self, aid: str, session: str):
        try:
            rid = self.storage.resolve_id_prefix(aid, session or None)
        except ValueError:
            return None
        return self.storage.get_archive(rid) if rid else None

    @staticmethod
    def _parse_import(raw: Any) -> list[Quote]:
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            sessions = raw.get("sessions")
            if isinstance(sessions, dict):
                items = []
                for umo, lst in sessions.items():
                    if isinstance(lst, list):
                        for it in lst:
                            if isinstance(it, dict):
                                merged = dict(it)
                                merged.setdefault("session", str(umo))
                                items.append(merged)
            elif isinstance(raw.get("quotes"), list):
                items = raw["quotes"]
            else:
                items = []
        else:
            items = []
        out: list[Quote] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            try:
                data = dict(it)
                if not str(data.get("id") or "").strip():
                    data["id"] = uuid.uuid4().hex
                out.append(Quote.from_dict(data))
            except Exception:  # noqa: BLE001
                continue
        return out

    def _row(self, item: dict) -> dict:
        rec = self.storage.get_archive(item["id"])
        if rec is None:
            return {}
        name, kind = title(rec.doc)
        transport, payload, forward = _transport(self.storage, rec)
        forward = transport == "forward"
        release_count = len(self.storage.release(rec.id)) if not forward else 0
        return {
            "id": rec.id, "code": rec.id[:8], "session": rec.session,
            "sender_id": (rec.doc.get("sender") or {}).get("id", ""),
            "sender_name": name,
            "kind": kind,
            "text": "\n".join(text_blocks(rec.doc, include_placeholders=True))[:500],
            # 旧式转发以合并转发发送，可用性由冻结快照决定；新转发长图按图片固化。
            "transport": transport,
            "forward_count": _forward_count(rec.doc, payload) if forward else 0,
            "image_count": release_count,
            "preview_count": release_count,
            "rendered_count": release_count,
            "status": rec.status, "error": rec.error,
            "materialized": bool(payload) if forward else bool(release_count),
            "archived_at_ts": rec.created_at,
        }

    async def get_quotes(self, **_kwargs) -> dict:
        return await self.list_quotes(**_kwargs)


def _maybe_date(value: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise SearchError(f"日期格式不对：{value}") from exc
