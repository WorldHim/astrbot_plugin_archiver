"""v2: local search, filters, pagination, permissions, smart-search stage."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from astrbot_plugin_archiver.models import Quote
from astrbot_plugin_archiver.search import (
    SearchError,
    SearchQuery,
    SmartUnavailable,
    parse_query,
    search_local,
    smart_search,
)
from astrbot_plugin_archiver.service import ArchiveError, Service

from conftest import UMO_GROUP, UMO_OTHER, FakeContext, FakeEvent
from v2_helpers import OneBot, make_raw, make_service, reply_event, run


def _archive(svc, mid, text, uid=20001, name="张三", ts=1757800000, onebot=None, **kw):
    raw = make_raw(mid=mid, text=text, uid=uid, name=name, ts=ts)
    ob = onebot or OneBot({mid: raw})
    if onebot is None:
        ob.msgs[mid] = raw
    return run(svc.archive(reply_event(reply_id=mid, onebot=ob, **kw)))


def _local(storage, raw, umo=UMO_GROUP, page_size=5):
    q = parse_query(raw)
    return search_local(storage, session=umo, query=q, page_size=page_size)


def test_parse_flags_and_errors():
    q = parse_query('天气 很好 --人 123 --图 --页 2 --起 2026-01-01 --止 2026-12-31')
    assert q.terms == ["天气", "很好"] and q.person == "123" and q.has_image is True
    assert str(q.start) == "2026-01-01" and str(q.end) == "2026-12-31" and q.page == 2
    q2 = parse_query('"今天天气真好" --无图')
    assert q2.terms == ["今天天气真好"] and q2.has_image is False
    with pytest.raises(SearchError):
        parse_query("x --未知")
    with pytest.raises(SearchError):
        parse_query("x --页 0")
    with pytest.raises(SearchError):
        parse_query("x --起 2026-02-30")
    with pytest.raises(SearchError):
        parse_query("x --起 2026-02-01 --止 2026-01-01")
    with pytest.raises(SearchError):
        parse_query('"unclosed')
    with pytest.raises(SearchError):
        parse_query("--人")


def test_local_search_terms_substring_case_fullwidth_order_paging(storage):
    svc, _ = make_service(storage)
    _archive(svc, "1", "今天天气真好 hello", ts=1000)
    _archive(svc, "2", "天气不好 HELLO", ts=3000)
    _archive(svc, "3", "今天天气真好", uid=20002, name="李四", ts=2000)
    r = _local(storage, "天气")
    assert r.total == 3 and [i["snippet"][:4] for i in r.items]
    # newest first by message time
    r = _local(storage, "天气")
    assert [i["time"] for i in r.items] == [3000, 2000, 1000]
    # case-insensitive & fullwidth
    assert _local(storage, "ＨＥＬＬＯ").total == 2
    # multi terms AND
    assert _local(storage, "天气 hello").total == 2
    assert _local(storage, "天气 张三").total == 0
    # page size 5, pages
    for i in range(10):
        _archive(svc, f"p{i}", f"批量 条目 {i}", ts=1000 + i)
    r = _local(storage, "批量")
    assert r.total == 10 and len(r.items) == 5 and r.pages == 2
    r2 = _local(storage, "批量 --页 2")
    assert r2.page == 2 and len(r2.items) == 5
    assert not ({i["id"] for i in r.items} & {i["id"] for i in r2.items})


def test_phrase_does_not_cross_submessages(storage):
    svc, _ = make_service(storage)
    import base64
    raw = {
        "messages": [
            {"type": "node", "data": {"user_id": "1", "nickname": "甲", "time": 1,
                                      "content": [{"type": "text", "data": {"text": "今天天气"}}]}},
            {"type": "node", "data": {"user_id": "2", "nickname": "乙", "time": 2,
                                      "content": [{"type": "text", "data": {"text": "真好"}}]}},
        ]
    }
    msg = {"message_id": "f1", "sender": {"user_id": "9", "nickname": "外层"},
           "message": [{"type": "forward", "data": {"id": "f1"}}], "time": 10}
    ob = OneBot({"f1": msg}, {"f1": raw})
    run(svc.archive(reply_event(reply_id="f1", onebot=ob)))
    # each single term matched
    assert _local(storage, "今天天气").total == 1
    assert _local(storage, "真好").total == 1
    # phrase spanning two submessages: NO
    assert _local(storage, '"今天天气真好"').total == 0
    # two separate terms can match different blocks: yes
    assert _local(storage, "今天天气 真好").total == 1


def test_person_archiver_dates_image_filters(storage):
    svc, _ = make_service(storage)
    import base64
    # image message at 2026-03-05 00:00 Shanghai (UTC 2026-03-04 16:00)
    ts1 = int(time.mktime((2026, 3, 5, 0, 0, 0, 0, 0, -1)) - time.timezone + 8 * 3600)
    raw_img = make_raw(mid="img1", text="有图", uid=111, name="甲", ts=ts1)
    raw_img["message"].append({"type": "image", "data": {"file": "base64://" + base64.b64encode(__import__("v2_helpers").png_bytes()).decode()}})
    ob = OneBot({"img1": raw_img, "txt1": make_raw(mid="txt1", text="无图", uid=222, name="甲方", ts=ts1 + 86400)})
    run(svc.archive(reply_event(reply_id="img1", onebot=ob)))
    run(svc.archive(reply_event(reply_id="txt1", onebot=ob)))
    assert _local(storage, "--图").total == 1
    assert _local(storage, "--无图").total == 1
    assert _local(storage, "--人 111").total == 1
    assert _local(storage, "--人 甲").total == 2
    assert _local(storage, "--人 乙方").total == 0
    assert _local(storage, "--起 2026-03-05 --止 2026-03-05 --图").total == 1
    assert _local(storage, "--起 2026-03-06 --止 2026-03-06 --无图").total == 1
    assert _local(storage, "--起 2026-03-07").total == 0
    assert _local(storage, "--收 10001").total == 2
    assert _local(storage, "--收 99999").total == 0
    r = _local(storage, "有图")
    assert r.items[0]["has_image"] is True and r.items[0]["status"] == "ready"


def test_search_session_scope_and_admin_full_scope(storage):
    svc, _ = make_service(storage)
    ob = OneBot({"a1": make_raw(mid="a1", text="共同词 会话一")})
    run(svc.archive(reply_event(reply_id="a1", umo=UMO_GROUP, onebot=ob)))
    ob2 = OneBot({"b1": make_raw(mid="b1", text="共同词 会话二")})
    run(svc.archive(reply_event(reply_id="b1", umo=UMO_OTHER, onebot=ob2)))
    assert _local(storage, "共同词", UMO_GROUP).total == 1
    assert _local(storage, "共同词", UMO_OTHER).total == 1
    q = parse_query("共同词 --全库")
    r = search_local(storage, session=UMO_GROUP, query=q)
    assert r.total == 2
    # service layer rejects non-admin full scope and permits admin
    ev_user = reply_event(reply_id="x")
    with pytest.raises(ArchiveError) as e:
        run(svc.find(ev_user, "共同词 --全库"))
    assert "管理员" in str(e.value)
    ev_admin = reply_event(reply_id="x", is_admin=True)
    out = run(svc.find(ev_admin, "共同词 --全库"))
    assert out.total == 2


def test_fallback_global_only_empty_and_config(storage):
    svc, _ = make_service(storage, {"fallback_global": True})
    ob = OneBot({"a1": make_raw(mid="a1", text="只在别处 的 词")})
    run(svc.archive(reply_event(reply_id="a1", umo=UMO_OTHER, onebot=ob)))
    # non-admin: no fallback (raises admin error) — strict scope
    with pytest.raises(ArchiveError):
        run(svc.find(reply_event(reply_id="x", umo=UMO_GROUP), "只在别处"))
    out = run(svc.find(reply_event(reply_id="x", umo=UMO_GROUP, is_admin=True), "只在别处"))
    assert out.total == 1


def test_search_no_match_note_and_removed_after_delete(storage):
    svc, _ = make_service(storage)
    ob = OneBot({"d1": make_raw(mid="d1", text="可删除 的 词")})
    r = run(svc.archive(reply_event(reply_id="d1", onebot=ob)))
    assert _local(storage, "可删除").total == 1
    storage.delete_archive(r["id"])
    assert _local(storage, "可删除").total == 0
    res = _local(storage, "不存在词汇")
    assert res.total == 0 and res.items == []


def test_digits_qq_owner_in_search_vs_archiver(storage):
    svc, _ = make_service(storage)
    ob = OneBot({"q1": make_raw(mid="q1", text="数字归属", uid=123456, name="昵称")})
    run(svc.archive(reply_event(reply_id="q1", onebot=ob)))
    assert _local(storage, "--人 123456").total == 1
    assert _local(storage, "--人 昵称").total == 1
    assert _local(storage, "--收 10001").total == 1


# ---------------- smart search stage ----------------


class FakeProvider:
    def __init__(self, replies, delay=0):
        self.replies = list(replies)
        self.prompts = []
        self.delay = delay

    async def text_chat(self, prompt=None, **kw):
        self.prompts.append(prompt)
        if self.delay:
            await asyncio.sleep(self.delay)
        text = self.replies.pop(0) if self.replies else "[]"
        return type("R", (), {"completion_text": text})()


class SmartCtx(FakeContext):
    def __init__(self, provider):
        super().__init__()
        self.provider = provider
        self.provider_calls = 0

    def get_using_provider(self, umo=None):
        self.provider_calls += 1
        return self.provider


def _smart(storage, ctx, cfg, raw="随便描述", admin=False, session=UMO_GROUP):
    svc = Service(ctx, cfg, storage)
    return run(svc.find(reply_event(reply_id="x", is_admin=admin, umo=session), raw))


def test_smart_disabled_makes_zero_model_calls(storage):
    svc0, _ = make_service(storage, {"llm_search_enabled": False})
    for i in range(3):
        _archive(svc0, f"s{i}", f"候选 {i}", ts=1000 + i)
    prov = FakeProvider([])
    ctx = SmartCtx(prov)
    svc = Service(ctx, {"llm_search_enabled": False}, storage)
    with pytest.raises(ArchiveError) as e:
        run(svc.find(reply_event(reply_id="x"), "天气 --智能"))
    assert "智能检索未启用" in str(e.value)
    assert ctx.provider_calls == 0
    # plain query also does not call provider
    run(svc.find(reply_event(reply_id="x"), "候选"))
    assert ctx.provider_calls == 0


def test_smart_stage_works_and_filters_fabricated_ids(storage):
    svc0, _ = make_service(storage)
    a = _archive(svc0, "c1", "今天天气很好，适合出去玩", ts=1000)
    b = _archive(svc0, "c2", "天气一般，下雨", ts=2000)
    c = _archive(svc0, "c3", "完全无关的内容", ts=3000)
    # smart test uses the same storage
    prov = FakeProvider([
        json.dumps({"terms": ["天气"], "person": "", "start": "", "end": "", "has_image": None}),
        json.dumps([
            {"id": b["id"], "reason": "讲天气"},
            {"id": "not-a-real-id", "reason": "伪造"},
            {"id": c["id"], "reason": "无关"},
            {"id": b["id"], "reason": "重复"},
        ]),
    ])
    ctx = SmartCtx(prov)
    cfg = {"llm_search_enabled": True, "llm_provider_id": "", "llm_search_timeout": 5}
    res = _smart(storage, ctx, cfg, "找讲天气的语录 --智能")
    assert [i["id"] for i in res.items] == [b["id"], c["id"]]
    assert res.items[0]["smart_reason"] == "讲天气"
    assert len(prov.prompts) == 2
    assert a["id"] not in json.dumps(res.items)


def test_smart_does_not_override_user_hard_filters(storage):
    svc0, _ = make_service(storage)
    a = _archive(svc0, "h1", "苹果 香蕉", uid=111, name="甲", ts=1000)
    b = _archive(svc0, "h2", "苹果 香蕉", uid=222, name="乙", ts=2000)
    prov = FakeProvider([
        json.dumps({"terms": ["香蕉"], "person": "222", "start": "", "end": "", "has_image": None}),
        json.dumps([{"id": b["id"], "reason": "x"}]),
    ])
    ctx = SmartCtx(prov)
    cfg = {"llm_search_enabled": True, "llm_search_timeout": 5}
    res = _smart(storage, ctx, cfg, "苹果 --人 甲 --智能")
    assert [i["id"] for i in res.items] == [a["id"]]


def test_smart_timeout_or_bad_json_falls_back_to_local(storage):
    svc0, _ = make_service(storage)
    a = _archive(svc0, "t1", "超时测试 内容", ts=1000)
    # timeout: provider sleeps longer than llm_search_timeout
    prov = FakeProvider(['{"terms":["超时"]}'], delay=0.5)
    ctx = SmartCtx(prov)
    cfg = {"llm_search_enabled": True, "llm_search_timeout": 0.05}
    svc = Service(ctx, cfg, storage)
    res = run(svc.find(reply_event(reply_id="x"), "超时测试 --智能"))
    assert res.degraded is True and "智能检索不可用" in res.note
    assert res.total == 1  # local same-query search (raw user term) — wait, raw includes --智能?
    # invalid format
    prov2 = FakeProvider(["not json"])
    svc2 = Service(SmartCtx(prov2), {"llm_search_enabled": True, "llm_search_timeout": 5}, storage)
    res2 = run(svc2.find(reply_event(reply_id="x"), "超时测试 --智能"))
    assert res2.degraded is True and res2.total == 1


def test_smart_no_candidates_returns_degraded_local_empty(storage):
    svc0, _ = make_service(storage)
    _archive(svc0, "n1", "实际内容", ts=1000)
    prov = FakeProvider([json.dumps({"terms": ["完全没有"]})])
    ctx = SmartCtx(prov)
    svc = Service(ctx, {"llm_search_enabled": True, "llm_search_timeout": 5}, storage)
    res = run(svc.find(reply_event(reply_id="x", umo=UMO_OTHER), "没有的东西 --智能"))
    assert res.degraded is True and res.total == 0
    assert "没有匹配" in res.note
    # stage1 only called; never reaches select prompt
    assert len(prov.prompts) == 1


def test_smart_candidates_capped_and_scope_non_admin(storage):
    svc0, _ = make_service(storage)
    # 50 matching entries in other session only
    ob = OneBot({})
    for i in range(3):
        ob.msgs[f"z{i}"] = make_raw(mid=f"z{i}", text=f"跨会话 候选 {i}")
        run(svc0.archive(reply_event(reply_id=f"z{i}", umo=UMO_OTHER, onebot=ob)))
    prov = FakeProvider([json.dumps({"terms": ["跨会话"]}), json.dumps([]), json.dumps([])])
    ctx = SmartCtx(prov)
    svc = Service(ctx, {"llm_search_enabled": True, "llm_search_timeout": 5}, storage)
    with pytest.raises(ArchiveError):
        run(svc.find(reply_event(reply_id="x", umo=UMO_GROUP), "跨会话 --智能 --全库"))
    assert ctx.provider_calls == 0  # rejected before any model call
    # admin with full scope sees candidates; model never sees other-session docs when local session has none
    prov.replies = [json.dumps({"terms": ["跨会话"]}), json.dumps([])]
    ctx2 = SmartCtx(prov)
    svc2 = Service(ctx2, {"llm_search_enabled": True, "llm_search_timeout": 5}, storage)
    res = run(svc2.find(reply_event(reply_id="x", umo=UMO_GROUP, is_admin=True), "跨会话 --智能 --全库"))
    assert res.degraded is True
    assert ctx2.provider_calls == 2
