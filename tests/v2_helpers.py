"""v2 helpers shared by the new unit test modules (pytest conftest/plugin fixtures
already redirect StarTools and provide FakeContext/FakeEvent)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import time
from pathlib import Path

from astrbot.api.message_components import ComponentType, Plain, Reply, At

from astrbot_plugin_archiver.render import RenderResult, probe_image
from astrbot_plugin_archiver.service import Service
from astrbot_plugin_archiver.v2_store import V2Store
from astrbot_plugin_archiver.models import Quote

from conftest import UMO_GROUP, UMO_OTHER, FakeContext, FakeEvent


PNG = None


def png_bytes(size=(24, 16), color=(210, 40, 50)):
    import io
    from PIL import Image as PILImage

    im = PILImage.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def make_raw(mid="m1", text="你好", uid=20001, name="张三", ts=1757800000, images=None):
    message = []
    if text:
        message.append({"type": "text", "data": {"text": text}})
    for im in images or []:
        message.append({"type": "image", "data": {"file": "base64://" + im}})
    return {
        "message_id": mid,
        "message": message,
        "sender": {"user_id": uid, "nickname": name},
        "time": ts,
    }


class OneBot:
    """In-memory OneBot responder returning data dicts (real aiocqhttp api shape)."""

    def __init__(self, msgs=None, forwards=None):
        self.msgs = dict(msgs or {})
        self.forwards = dict(forwards or {})
        self.calls = []
        self.sent_counter = 500

    def responses(self):
        def get_msg(**params):
            mid = str(params.get("message_id"))
            if mid not in self.msgs:
                return {"status": "failed"}
            return dict(self.msgs[mid])

        def get_forward_msg(**params):
            fid = str(params.get("message_id") or params.get("id") or "")
            value = self.forwards.get(fid, [])
            if isinstance(value, dict):
                value = value.get("messages") or value.get("message") or value.get("nodes") or []
            return {"messages": list(value)}

        def send(**params):
            self.sent_counter += 1
            return {"message_id": self.sent_counter}

        return {
            "get_msg": get_msg,
            "get_forward_msg": get_forward_msg,
            "send_group_msg": send,
            "send_private_msg": send,
            "send_group_forward_msg": send,
            "send_private_forward_msg": send,
        }

    async def call_action(self, action, **params):
        self.calls.append((action, params))
        fn = self.responses().get(action)
        if fn is None:
            return None
        return fn(**params)


class ApiBot:
    def __init__(self, onebot):
        self.api = onebot


def reply_event(reply_id="m1", text="保存", uid="10001", name="tester", is_admin=False,
                umo=UMO_GROUP, self_id="9000", group_id="12345", components=None, onebot=None):
    r = Reply(id=str(reply_id), message_str="")
    comps = list(components or []) or [r]
    ev = FakeEvent(
        uid=uid, unified_msg_origin=umo, message=comps, self_id=self_id,
        is_admin=is_admin, group_id=group_id,
    )
    ev.message_str = text
    ev._sender_name = name
    ev.message_obj.message = comps
    if onebot is not None:
        ev.bot = ApiBot(onebot)
    return ev


def png_message(mid="m1", uid=20001, name="张三", ts=1757800000, n=1, text=None):
    import base64

    imgs = [base64.b64encode(png_bytes((16 + i * 4, 12), (30 + i * 20, 90, 180))).decode() for i in range(n)]
    return make_raw(mid=mid, text=text, uid=uid, name=name, ts=ts, images=imgs)


def make_service(storage: V2Store | None = None, config=None):
    ctx = FakeContext()
    if storage is None:
        storage = V2Store("astrbot_plugin_archiver")
    return Service(ctx, config, storage), storage


def archive_png(service, mid="m1", onebot=None, **kwargs):
    onebot = onebot or OneBot({str(mid): png_message(mid=mid, **kwargs)})
    ev = reply_event(reply_id=str(mid), onebot=onebot)
    result = asyncio.run(service.archive(ev))
    return result


async def _afetch_image(data):
    import base64

    return base64.b64decode(data["file"].split("base64://", 1)[1])


async def _afetch_forward(fid):
    return {"messages": []}


def make_direct_release(store: V2Store, quote: Quote, doc: dict, images: dict[str, bytes],
                        infos: dict, release: list[str]):
    """Directly use store.save_archive with given release digests."""
    store.save_archive(quote, doc, images, infos, release)


def simple_png_release(store: V2Store):
    png = png_bytes((40, 30))
    result = RenderResult(png=png, width=40, height=30)
    digest = store.save_rendered(result)
    return digest, result


def save_old_forward(store: V2Store, doc: dict, images: dict[str, bytes] | None = None,
                     infos: dict | None = None, message_id: str | None = None):
    """直接写入一条旧式（冻结转发快照）的 ready 转发存档，模拟历史数据。"""
    from astrbot_plugin_archiver.forward import build_forward_release

    payload = build_forward_release(doc)
    sender = doc.get("sender") or {}
    quote = Quote(
        id=doc["id"], session=UMO_GROUP, message_id=message_id or f"old-{doc['id'][:12]}",
        sender_id=str(sender.get("id") or ""), sender_name=str(sender.get("name") or "合并转发"),
        text="[聊天记录]", forward_nodes=[], archived_at_ts=123.0,
    )
    store.save_archive(quote, doc, images or {}, infos or {}, [], forward_payload=payload)
    return quote.id, payload


def run(coro):
    return asyncio.run(coro)
