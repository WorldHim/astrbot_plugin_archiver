"""v2 management REST API tests against real V2Store + real Pillow."""
from __future__ import annotations

import asyncio
import base64
import json

import pytest

from astrbot.api.web import request

from astrbot_plugin_archiver import web_api
from astrbot_plugin_archiver.models import Quote
from astrbot_plugin_archiver.web_api import QuoteWebApi

from conftest import UMO_GROUP, UMO_OTHER
from v2_helpers import OneBot, make_raw, make_service, png_bytes, png_message, reply_event, run


class FakeQuery:
    def __init__(self, data):
        self._data = data

    def get(self, key, default=None):
        return self._data.get(key, default)

    def getlist(self, key):
        v = self._data.get(key)
        return v if isinstance(v, list) else ([v] if v is not None else [])


def _set_query(data, body=None):
    request.query = FakeQuery(data)
    async def j(default=None):
        return body
    request._json_body = body
    request.json = j


@pytest.fixture
def web(storage):
    svc, _ = make_service(storage)
    return QuoteWebApi(svc), svc, storage


def _archive(svc, mid, text, **kw):
    ob = OneBot({mid: make_raw(mid=mid, text=text, **kw)})
    return run(svc.archive(reply_event(reply_id=mid, onebot=ob)))


def test_list_sessions_and_detail_and_image(web):
    api, svc, storage = web
    a = _archive(svc, "w1", "管理页 文本")
    b = _archive(svc, "w2", "管理页 图片", name="李四")
    _set_query({"page": 1, "page_size": 20, "keyword": "管理页"})
    res = run(api.list_quotes())
    assert res["status"] == "ok"
    data = res["data"]
    assert data["total"] == 2 and data["page"] == 1 and data["pages"] == 1
    row = [q for q in data["quotes"] if q["id"] == a["id"]][0]
    for key in ("id", "code", "session", "sender_id", "sender_name", "kind", "text",
                "image_count", "preview_count", "rendered_count", "status", "error",
                "materialized", "archived_at_ts"):
        assert key in row
    assert row["status"] == "ready" and row["image_count"] == 1 and row["materialized"]
    # detail
    _set_query({"quote_id": a["id"], "session": UMO_GROUP})
    det = run(api.get_quote_detail())
    assert det["status"] == "ok"
    d = det["data"]
    assert d["id"] == a["id"] and d["status"] == "ready" and d["pristine"] is True
    assert d["sender_name"] == "张三" and d["sender_id"] == "20001"
    assert "管理页 文本" in d["text"] and d["preview_count"] == 1 and d["has_release"] is True
    # image
    _set_query({"quote_id": a["id"], "index": 0})
    img = run(api.get_image())
    assert img["status"] == "ok" and img["data"]["mime"] == "image/png"
    raw = base64.b64decode(img["data"]["b64"])
    assert raw == storage.release_paths(a["id"])[0].read_bytes()
    # out-of-range
    _set_query({"quote_id": a["id"], "index": 2})
    assert run(api.get_image())["status"] == "error"
    # sessions
    _set_query({})
    s = run(api.list_sessions())
    assert s["status"] == "ok" and s["data"]["sessions"][0]["session"] == UMO_GROUP


def test_list_filters_and_errors(web):
    api, svc, storage = web
    _archive(svc, "f1", "甲 内容 hello", uid=111, name="甲")
    _archive(svc, "f2", "乙 内容", uid=222, name="乙")
    _set_query({"keyword": "甲 内容"})
    assert run(api.list_quotes())["data"]["total"] == 1  # terms AND, both hit in one doc
    _set_query({"keyword": "内容"})
    assert run(api.list_quotes())["data"]["total"] == 2
    _set_query({"person": "111"})
    assert run(api.list_quotes())["data"]["total"] == 1
    _set_query({"person": "甲"})
    assert run(api.list_quotes())["data"]["total"] == 1
    _set_query({"start": "not-a-date"})
    r = run(api.list_quotes())
    assert r["status"] == "error" and "查询条件有误" in r["message"]
    _set_query({"has_image": "1"})
    assert run(api.list_quotes())["data"]["total"] == 0
    _set_query({"session": UMO_OTHER})
    assert run(api.list_quotes())["data"]["total"] == 0


def test_delete_and_batch_delete_clean_index(web):
    api, svc, storage = web
    a = _archive(svc, "d1", "删除一")
    b = _archive(svc, "d2", "删除二")
    _set_query({}, {"id": a["id"], "session": UMO_GROUP})
    r = run(api.delete_quote())
    assert r["status"] == "ok" and r["data"]["deleted"] == a["id"]
    assert storage.get_archive(a["id"]) is None
    _set_query({"quote_id": a["id"]})
    assert run(api.get_quote_detail())["status"] == "error"
    # batch with one missing + one good
    _set_query({}, {"items": [{"id": b["id"], "session": UMO_GROUP}, {"id": "no-such-id"}]})
    r2 = run(api.batch_delete_quotes())
    assert r2["status"] == "ok"
    assert r2["data"]["deleted"] == [b["id"]] and len(r2["data"]["failed"]) == 1
    _set_query({}, {"items": []})
    assert run(api.batch_delete_quotes())["status"] == "error"


def test_rebuild_and_import(web):
    api, svc, storage = web
    # import legacy via API
    payload = {"quotes": [{
        "id": "imp1" * 8, "session": UMO_GROUP, "message_id": "x1", "sender_id": "1",
        "sender_name": "旧人", "text": "导入的旧文字", "archived_at_ts": 1700000000,
    }]}
    _set_query({}, payload)
    r = run(api.import_quotes())
    assert r["status"] == "ok" and r["data"]["added"] == 1
    rec = storage.get_archive(payload["quotes"][0]["id"])
    assert rec.status == "legacy"
    # re-import skipped
    _set_query({}, payload)
    assert run(api.import_quotes())["data"] == {"added": 0, "skipped": 1}
    # list shows legacy + error
    _set_query({"keyword": "导入"})
    q = run(api.list_quotes())["data"]["quotes"]
    assert q and q[0]["status"] == "legacy" and q[0]["error"]
    # legacy image cannot be fetched
    _set_query({"quote_id": rec.id, "index": 0})
    assert run(api.get_image())["status"] == "error"
    # rebuild endpoint
    _set_query({}, {"id": rec.id})
    rb = run(api.rebuild())
    assert rb["status"] == "ok" and rb["data"]["status"] == "ready"
    _set_query({"quote_id": rec.id, "index": 0})
    im = run(api.get_image())
    assert im["status"] == "ok"
    # rebuild again idempotent
    _set_query({}, {"id": rec.id})
    assert run(api.rebuild())["status"] == "ok"


def test_import_accepts_sessions_shape_and_list(web):
    api, svc, storage = web
    _set_query({}, {"sessions": {UMO_OTHER: [
        {"id": "imp2" * 8, "message_id": "m", "sender_id": "2", "sender_name": "乙", "text": "按会话导入"}
    ]}})
    r = run(api.import_quotes())
    assert r["data"]["added"] == 1
    rec = storage.get_archive("imp2" * 8)
    assert rec.session == UMO_OTHER and "按会话导入" in rec.doc["content"][0]["text"]
    _set_query({}, {"quotes": []})
    assert run(api.import_quotes())["status"] == "error"


def test_api_errors_and_registered_routes(storage):
    from conftest import FakeContext
    from astrbot_plugin_archiver.web_api import register_web_apis
    ctx = FakeContext()
    svc, _ = make_service(storage)
    svc.context = ctx
    register_web_apis(svc)
    routes = ctx.registered_web_apis
    assert len(routes) == 8
    methods = {r[0].rsplit("/api/", 1)[-1]: r[2] for r in routes}
    assert methods["quotes/rebuild"] == ["POST"] and methods["image"] == ["GET"]
    api = QuoteWebApi(svc)
    _set_query({})
    assert run(api.get_quote_detail())["status"] == "error"
    assert run(api.get_image())["status"] == "error"
    _set_query({}, {})
    assert run(api.delete_quote())["status"] == "error"
    assert run(api.delete_quote())["status"] == "error"


def test_new_forward_archive_is_image_with_preview(web):
    """新保存的合并转发固化为带头像长图：管理页按图片展示并可预览。"""
    import base64 as _b64
    from v2_helpers import png_bytes as _png
    api, svc, storage = web
    inner = {"messages": [
        {"type": "node", "data": {"user_id": "30003", "nickname": "丙", "time": 3, "content": [
            {"type": "text", "data": {"text": "转发图片"}},
            {"type": "image", "data": {"file": "base64://" + _b64.b64encode(_png((10, 10))).decode()}},
        ]}},
    ]}
    msg = {"message_id": "wf1", "sender": {"user_id": "20001", "nickname": "外层"},
           "message": [{"type": "forward", "data": {"id": "fwd1"}}], "time": 100}
    ob = OneBot({"wf1": msg}, {"fwd1": inner})
    res = run(svc.archive(reply_event(reply_id="wf1", onebot=ob)))
    _set_query({"page": 1, "page_size": 20})
    rows = run(api.list_quotes())["data"]["quotes"]
    row = [q for q in rows if q["id"] == res["id"]][0]
    assert row["transport"] == "image" and row["forward_count"] == 0
    assert row["image_count"] == 1 and row["preview_count"] == 1 and row["rendered_count"] == 1
    assert row["materialized"] is True
    _set_query({"quote_id": res["id"], "session": UMO_GROUP})
    d = run(api.get_quote_detail())["data"]
    assert d["transport"] == "image" and d["forward_count"] == 0
    assert d["has_release"] is True and d["preview_count"] == 1
    _set_query({"quote_id": res["id"], "index": 0})
    img = run(api.get_image())
    assert img["status"] == "ok" and img["data"]["mime"] == "image/png"
    assert _b64.b64decode(img["data"]["b64"]).startswith(b"\x89PNG")


def test_old_snapshot_forward_archive_transport_fields_and_no_image(web):
    """历史/旧式冻结快照转发：管理页仍显示合并转发、无图片预览。"""
    from v2_helpers import save_old_forward
    from v2_helpers import png_bytes as _png
    import hashlib
    from astrbot_plugin_archiver.render import probe_image
    api, svc, storage = web
    png = _png((10, 10))
    digest = hashlib.sha256(png).hexdigest()
    info = probe_image(png)
    doc = {"kind": "forward", "id": "f" * 32, "sender": {"id": "20001", "name": "外层"},
           "timestamp": 100, "content": [],
           "children": [
               {"sender": {"id": "30003", "name": "丙"}, "timestamp": 3,
                "content": [{"type": "text", "text": "转发图片"},
                            {"type": "image", "resource": digest}]},
           ]}
    aid, payload = save_old_forward(storage, doc, {digest: png}, {digest: info})
    _set_query({"page": 1, "page_size": 20})
    rows = run(api.list_quotes())["data"]["quotes"]
    row = [q for q in rows if q["id"] == aid][0]
    assert row["transport"] == "forward" and row["forward_count"] == 1
    assert row["image_count"] == 0 and row["preview_count"] == 0 and row["rendered_count"] == 0
    assert row["materialized"] is True
    _set_query({"quote_id": aid, "session": UMO_GROUP})
    d = run(api.get_quote_detail())["data"]
    assert d["transport"] == "forward" and d["forward_count"] == 1
    assert d["has_release"] is True and d["preview_count"] == 0
    _set_query({"quote_id": aid, "index": 0})
    img = run(api.get_image())
    assert img["status"] != "ok" and "合并转发" in str(img.get("message") or img.get("data") or "")


def test_legacy_forward_still_shows_forward_transport(web):
    """旧版 legacy 转发待重建为合并转发，管理页仍按合并转发展示。"""
    from astrbot_plugin_archiver.models import Quote
    api, svc, storage = web
    doc = {"kind": "forward", "id": "e" * 32, "sender": {"id": "1", "name": "合并转发"},
           "timestamp": 0, "children": [{"sender": {"id": "2", "name": "人"}, "timestamp": 0,
                                         "content": [{"type": "text", "text": "旧转发"}]}],
           "content": []}
    q = Quote(id=doc["id"], session=UMO_GROUP, message_id="oldfw", sender_id="1",
              sender_name="合并转发", text="[聊天记录]", forward_nodes=[], archived_at_ts=1.0)
    with storage._db() as conn:
        storage._import_legacy_quote(conn, q)
        conn.execute("UPDATE v2_archives SET doc=? WHERE id=?", (json.dumps(doc, ensure_ascii=False), q.id))
    with storage._db() as conn:
        row = conn.execute("SELECT status FROM v2_archives WHERE id=?", (q.id,)).fetchone()
        assert row["status"] == "legacy"
    _set_query({"page": 1, "page_size": 20})
    rows = run(api.list_quotes())["data"]["quotes"]
    row = [x for x in rows if x["id"] == q.id][0]
    assert row["transport"] == "forward" and row["forward_count"] == 1
    _set_query({"quote_id": q.id, "session": UMO_GROUP})
    d = run(api.get_quote_detail())["data"]
    assert d["transport"] == "forward"
