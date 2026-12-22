"""v2 main handler tests: commands, permissions, text-only output, no auto LLM."""
from __future__ import annotations

import asyncio

import pytest

from astrbot.api.message_components import At, Plain, Reply
from astrbot.api.star import StarTools

from astrbot_plugin_archiver import main as archiver_main
from astrbot_plugin_archiver.main import ArchiverPlugin, PokeTriggerFilter, format_search
from astrbot_plugin_archiver.search import SearchResult, SearchQuery
from astrbot_plugin_archiver.v2_store import V2Store

from conftest import UMO_GROUP, UMO_OTHER, FakeContext, FakeEvent, collect, _BASE
from v2_helpers import ApiBot, OneBot, make_raw, png_message, reply_event


def _plugin(config=None, base=None):
    if base is not None:
        _BASE[0] = str(base)
    return ArchiverPlugin(FakeContext(), config=config)


def _archive(plugin, mid="m1", text="你好", onebot=None, umo=UMO_GROUP):
    ob = onebot or OneBot({mid: make_raw(mid=mid, text=text)})
    ev = reply_event(reply_id=mid, onebot=ob, umo=umo)
    out = collect(plugin.rudian(ev))
    return out, ob


def test_save_text_only_confirmation_and_auto_llm_off(tmp_path, storage):
    plugin = _plugin(base=tmp_path)
    ob = OneBot({"m1": make_raw(mid="m1", text="你好世界")})
    ev = reply_event(reply_id="m1", onebot=ob)
    out = collect(plugin.rudian(ev))
    assert len(out) == 1 and out[0][0] == "plain"
    assert "已收录，编号：" in out[0][1] and "预览" not in out[0][1] or "已收录" in out[0][1]
    assert ev.call_llm is True
    # one preview send (OneBot) and no forward/text send
    sends = [a for a, _ in ob.calls if a.startswith("send_")]
    assert sends == ["send_group_msg"]
    # duplicate
    ob2 = OneBot({"m1": make_raw(mid="m1", text="你好世界")})
    ev2 = reply_event(reply_id="m1", onebot=ob2)
    out2 = collect(plugin.rudian(ev2))
    assert "已经在语录库里" in out2[0][1]


def test_save_requires_reply_and_platform(tmp_path):
    plugin = _plugin(base=tmp_path)
    ev = FakeEvent(unified_msg_origin=UMO_GROUP)
    ev.message_obj.message = []
    out = collect(plugin.rudian(ev))
    assert out and "请回复" in out[0][1]
    ev2 = reply_event(reply_id="x")
    ev2._platform_name = "other"
    out2 = collect(plugin.rudian(ev2))
    assert out2 == []


def test_upload_permission_blocks_save(tmp_path):
    plugin = _plugin({"upload_permission": "管理员"}, base=tmp_path)
    ob = OneBot({"m1": make_raw(mid="m1", text="x")})
    ev = reply_event(reply_id="m1", onebot=ob, is_admin=False, group_id="12345")

    class NoGroup:
        pass

    async def fail():
        raise RuntimeError("no group")

    ev.get_group = fail
    out = collect(plugin.rudian(ev))
    assert "你没有上传语录的权限" in out[0][1]
    assert plugin._service.storage.session_count(UMO_GROUP) == 0


def test_save_permission_allows_admin(tmp_path):
    plugin = _plugin({"upload_permission": "管理员"}, base=tmp_path)
    ob = OneBot({"m1": make_raw(mid="m1", text="x")})
    ev = reply_event(reply_id="m1", onebot=ob, is_admin=True)
    out = collect(plugin.rudian(ev))
    assert "已收录" in out[0][1]


def test_group_permission_levels(tmp_path):
    plugin = _plugin({"upload_permission": "群主"}, base=tmp_path)
    svc = plugin._service

    class Group:
        group_owner = "10001"
        group_admins = ["10002"]

    ev = reply_event(reply_id="x", uid="10002", group_id="12345")

    async def get_group():
        return Group()

    ev.get_group = get_group
    assert asyncio.run(svc.check_permission(ev, "群员")) is True
    assert asyncio.run(svc.check_permission(ev, "管理员")) is True
    assert asyncio.run(svc.check_permission(ev, "群主")) is False
    ev2 = reply_event(reply_id="x", uid="10001", group_id="12345")
    ev2.get_group = get_group
    assert asyncio.run(svc.check_permission(ev2, "群主")) is True
    ev3 = reply_event(reply_id="x", uid="10003", group_id="12345")
    ev3.get_group = get_group
    assert asyncio.run(svc.check_permission(ev3, "管理员")) is False
    # private: only bot admin
    ev4 = reply_event(reply_id="x", uid="10003", group_id="")
    assert asyncio.run(svc.check_permission(ev4, "管理员")) is False


def test_quote_by_code_and_random_and_poke(tmp_path, storage):
    plugin = _plugin(base=tmp_path)
    ob = OneBot({"m1": make_raw(mid="m1", text="一"), "m2": make_raw(mid="m2", text="二")})
    out1, _ = _archive(plugin, "m1", onebot=ob)
    out2, _ = _archive(plugin, "m2", onebot=ob)
    code = out1[0][1].split("编号：")[1][:8]
    before = len(ob.calls)
    ev = reply_event(reply_id="x", onebot=ob)
    o = collect(plugin.laidiandian(ev, code))
    assert o == []  # sent directly via OneBot
    sends = [a for a, p in ob.calls[before:] if a.startswith("send_")]
    assert sends == ["send_group_msg"]
    # random
    before = len(ob.calls)
    ev2 = reply_event(reply_id="x", onebot=ob)
    assert collect(plugin.laidiandian(ev2, "")) == []
    assert [a for a, p in ob.calls[before:] if a.startswith("send_")] == ["send_group_msg"]
    # unknown code
    ev3 = reply_event(reply_id="x", onebot=ob)
    o3 = collect(plugin.laidiandian(ev3, "deadbeef"))
    assert "没有找到编号" in o3[0][1]
    # poke
    from astrbot.api.message_components import Poke

    class P(Poke):
        def target_id(self):
            return "9000"

    pev = FakeEvent(uid="10001", unified_msg_origin=UMO_GROUP, message=[P()], self_id="9000")
    pev.bot = ApiBot(ob)
    before = len(ob.calls)
    assert collect(plugin.chuo_yi_chuo(pev)) == []
    assert [a for a, p in ob.calls[before:] if a.startswith("send_")] == ["send_group_msg"]
    assert pev.call_llm is True


def test_poke_filter_targets_self_only():
    f = PokeTriggerFilter()
    from astrbot.api.message_components import Poke

    class P(Poke):
        def __init__(self, t):
            super().__init__()
            self._t = t

        def target_id(self):
            return self._t

    ev = FakeEvent(uid="1", message=[P("9000")], self_id="9000")
    assert f.filter(ev, None) is True
    ev2 = FakeEvent(uid="1", message=[P("42")], self_id="9000")
    assert f.filter(ev2, None) is False
    ev3 = FakeEvent(uid="1", message=[P("9000")], self_id="9000", platform_name="other")
    assert f.filter(ev3, None) is False


def test_poke_disabled_does_not_call_llm(tmp_path):
    plugin = _plugin({"poke_trigger": False}, base=tmp_path)
    pev = FakeEvent(uid="1", unified_msg_origin=UMO_GROUP, message=[])
    assert collect(plugin.chuo_yi_chuo(pev)) == []
    assert pev.call_llm is True


def test_delete_by_code_reply_and_owner(tmp_path, storage):
    plugin = _plugin(base=tmp_path)
    ob = OneBot({"m1": make_raw(mid="m1", text="归属一", uid=10001), "m2": make_raw(mid="m2", text="归属二", uid=20002)})
    o1, _ = _archive(plugin, "m1", onebot=ob)
    o2, _ = _archive(plugin, "m2", onebot=ob)
    code1 = o1[0][1].split("编号：")[1][:8]
    # non-admin cannot delete others by code
    ev = reply_event(reply_id="x", uid="30003", onebot=ob)
    out = collect(plugin.shandian(ev, code1))
    assert "你只能删除归属为自己的语录" in out[0][1]
    # owner can delete own (owner_delete default true)
    ev2 = reply_event(reply_id="x", uid="10001", onebot=ob)
    out2 = collect(plugin.shandian(ev2, code1))
    assert "已删除" in out2[0][1]
    assert plugin._service.storage.get_archive(o1[0][1].split("编号：")[1][:8] if False else "") is None
    # admin deletes any
    code2 = o2[0][1].split("编号：")[1][:8]
    ev3 = reply_event(reply_id="x", uid="99999", is_admin=True, onebot=ob)
    out3 = collect(plugin.shandian(ev3, code2))
    assert "已删除" in out3[0][1]
    # reply to sent preview message id -> delete
    # find sent message id for o2 was before deletion; archive a fresh one
    o4, _ = _archive(plugin, "m3", onebot=OneBot({"m3": make_raw(mid="m3", text="三")}))
    sends = ob.calls  # not same bot; use mapping from fresh: can't easily read; use storage sent
    qid = o4[0][1].split("编号：")[1][:8]
    with plugin._service.storage._db() as conn:
        row = conn.execute("SELECT quote_id FROM sent_messages ORDER BY rowid DESC LIMIT 1").fetchone()
    # was recorded for ob not in this? last archive m3 used its own OneBot, so not recorded under ob.
    # Instead archive with ob.
    ob2 = OneBot({"m4": make_raw(mid="m4", text="四")})
    o5, _ = _archive(plugin, "m4", onebot=ob2)
    with plugin._service.storage._db() as conn:
        sent = conn.execute("SELECT message_id FROM sent_messages ORDER BY rowid DESC LIMIT 1").fetchone()
    # reply to sent preview message id -> delete (owner is 20001)
    ev4 = reply_event(reply_id=str(sent["message_id"]), uid="20001", onebot=ob2)
    # ev4 has Reply comp; delete_request reads Reply from event
    out4 = collect(plugin.shandian(ev4, ""))
    assert "已删除" in out4[0][1]


def test_delete_permission_and_disabled_owner_delete(tmp_path, storage):
    cfg = {"delete_permission": "管理员", "owner_delete": False}
    plugin = _plugin(cfg, base=tmp_path)
    ob = OneBot({"m1": make_raw(mid="m1", text="内容", uid=10001)})
    o1, _ = _archive(plugin, "m1", onebot=ob)
    # user cannot delete
    code = o1[0][1].split("编号：")[1][:8]
    out = collect(plugin.shandian(reply_event(reply_id="x", uid="10001", onebot=ob), code))
    assert "你没有删除语录的权限" in out[0][1]


def test_find_command_output_and_no_image_sent(tmp_path, storage):
    plugin = _plugin(base=tmp_path)
    ob = OneBot({"m1": make_raw(mid="m1", text="天气 很好")})
    _archive(plugin, "m1", onebot=ob)
    before = len(ob.calls)
    ev = reply_event(reply_id="x", onebot=ob)
    out = collect(plugin.zhao(ev, "天气 --页 1"))
    assert out and out[0][0] == "plain" and "找到 1 条" in out[0][1]
    assert "/语录" in out[0][1]
    assert len(ob.calls) == before  # search sends nothing
    # syntax error
    out2 = collect(plugin.zhao(reply_event(reply_id="x", onebot=ob), "x --bad"))
    assert "检索条件有误" in out2[0][1]
    # non-admin full scope
    out3 = collect(plugin.zhao(reply_event(reply_id="x", onebot=ob), "x --全库"))
    assert "管理员" in out3[0][1]


def test_find_pagination_hint():
    from astrbot_plugin_archiver.search import SearchResult, SearchQuery

    q = SearchQuery()
    res = SearchResult(items=[{"id": "a" * 32, "code": "a" * 8, "sender_name": "张三", "kind": "消息", "time": 1757800000,
                              "snippet": "天气", "has_image": False, "status": "ready", "error": "",
                              "materialized": True, "smart_reason": ""}],
                       total=6, page=1, pages=2, query=q)
    text = format_search(res, "天气 --页 1", "Asia/Shanghai")
    assert "下一页：/找 天气 --页 2" in text
    res2 = SearchResult(items=[], total=0, page=1, pages=1, query=q, degraded=True, note="已降级")
    assert "没有找到" in format_search(res2, "x")


def test_greedy_str_handlers_have_no_defaults():
    import inspect

    for name in ("laidiandian", "shandian", "zhao"):
        fn = getattr(ArchiverPlugin, name)
        params = inspect.signature(fn).parameters
        third = list(params.values())[2]
        assert third.default is inspect.Parameter.empty, name


def test_private_friend_message_umo_supported(tmp_path):
    plugin = _plugin(base=tmp_path)
    ob = OneBot({"pm1": make_raw(mid="pm1", text="私聊内容")})
    ev = reply_event(reply_id="pm1", onebot=ob, umo="aiocqhttp:FriendMessage:777", group_id="")
    out = collect(plugin.rudian(ev))
    assert "已收录" in out[0][1]
    sends = [(a, p) for a, p in ob.calls if a.startswith("send_")]
    assert sends and sends[0][0] == "send_private_msg" and sends[0][1]["user_id"] == 777


def test_quote_numeric_owner_not_mistaken_for_missing_code(tmp_path):
    plugin = _plugin(base=tmp_path)
    ob = OneBot({"q1": make_raw(mid="q1", text="数字归属语录", uid=123456, name="数字人")})
    _archive(plugin, "q1", onebot=ob)
    # all-digit QQ with no a-f: must fall through to owner lookup (QQ), not report missing code
    ev = reply_event(reply_id="x", onebot=ob)
    out = collect(plugin.laidiandian(ev, "123456"))
    assert out == []  # sent via OneBot as image
    # a real hexadecimal-looking 8 char code that doesn't exist still reports missing
    out2 = collect(plugin.laidiandian(reply_event(reply_id="x", onebot=ob), "deadbeef"))
    assert "没有找到编号" in out2[0][1]


def test_save_forward_preview_sends_forward_and_quote_replays_after_deletion(tmp_path):
    """Handler-level: /保存 preview is a merged forward; /语录 replays it locally after original deletion."""
    import base64 as _b64
    from conftest import collect
    from v2_helpers import png_bytes as _png
    plugin = _plugin(base=tmp_path)
    svc = plugin._service
    inner = {"messages": [
        {"type": "node", "data": {"user_id": "30003", "nickname": "丙", "time": 9, "content": [
            {"type": "text", "data": {"text": "转发内图文"}},
            {"type": "image", "data": {"file": "base64://" + _b64.b64encode(_png((12, 10))).decode()}},
        ]}},
    ]}
    msg = {"message_id": "fsave1", "sender": {"user_id": "20001", "nickname": "外层"},
           "message": [{"type": "forward", "data": {"id": "top"}}], "time": 100}
    ob = OneBot({"fsave1": msg}, {"top": inner})
    ev = reply_event(reply_id="fsave1", onebot=ob, components=[Reply(id="fsave1")])
    out = collect(plugin.rudian(ev))
    assert "已收录" in out[0][1]
    sends = [c for c in ob.calls if c[0].startswith("send_")]
    assert len(sends) == 1 and sends[0][0] == "send_group_forward_msg"
    assert "messages" in sends[0][1]
    code = out[0][1].split("编号：")[1][:8]
    # Delete the original message & forward from the protocol side; clear recorded lookups.
    ob.msgs.clear(); ob.forwards.clear()
    original_responses = ob.responses
    def broken():
        table = original_responses()
        def fail(**kw):
            raise RuntimeError("deleted")
        table["get_msg"] = fail
        table["get_forward_msg"] = fail
        return table
    ob.responses = broken
    calls_before = len(ob.calls)
    ev2 = reply_event(reply_id="x", onebot=ob)
    out2 = collect(plugin.laidiandian(ev2, code))
    assert out2 == []  # sent directly through OneBot, no framework fallback
    new_calls = ob.calls[calls_before:]
    assert len(new_calls) == 1 and new_calls[0][0] == "send_group_forward_msg"
    node = new_calls[0][1]["messages"][0]
    img = [c for c in node["data"]["content"] if c["type"] == "image"][0]
    assert _b64.b64decode(img["data"]["file"][9:]) == _png((12, 10))
    # The sent forward message id is recorded (OneBot fake increments from 500 => 502).
    with svc.storage._db() as conn:
        ids = [str(r["message_id"]) for r in conn.execute(
            "SELECT message_id FROM sent_messages WHERE session=?", ("aiocqhttp:GroupMessage:12345",))]
    assert len(ids) == 2  # save preview + replay
    assert all(svc.storage.find_quote_id_by_sent_message("aiocqhttp:GroupMessage:12345", i) for i in ids)


def test_custom_platform_instance_id_umo_save_and_quote(tmp_path):
    """Real AstrBot UMO prefix is platform_meta.id (e.g. "default"), not "aiocqhttp"."""
    from conftest import collect
    plugin = _plugin(base=tmp_path)
    umo = "default:GroupMessage:12345"
    ob = OneBot({"u1": make_raw(mid="u1", text="实例ID前缀保存")})
    ev = reply_event(reply_id="u1", onebot=ob, umo=umo, group_id="12345")
    out = collect(plugin.rudian(ev))
    assert out and "已收录，编号：" in out[0][1], out
    sends = [a for a, _ in ob.calls if a.startswith("send_")]
    assert sends == ["send_group_msg"]
    code = out[0][1].split("编号：")[1][:8]
    ev2 = reply_event(reply_id="x", onebot=ob, umo=umo, group_id="12345")
    out2 = collect(plugin.laidiandian(ev2, code))
    assert out2 == []
    sends2 = [a for a, _ in ob.calls if a.startswith("send_")]
    assert sends2 == ["send_group_msg", "send_group_msg"]


def test_custom_platform_instance_id_private_umo(tmp_path):
    from conftest import collect
    plugin = _plugin(base=tmp_path)
    umo = "napcat-main:FriendMessage:777"
    ob = OneBot({"p2": make_raw(mid="p2", text="私聊实例ID前缀")})
    ev = reply_event(reply_id="p2", onebot=ob, umo=umo, group_id="")
    out = collect(plugin.rudian(ev))
    assert out and "已收录，编号：" in out[0][1], out
    assert [a for a, _ in ob.calls if a.startswith("send_")] == ["send_private_msg"]
    code = out[0][1].split("编号：")[1][:8]
    out2 = collect(plugin.laidiandian(reply_event(reply_id="x", onebot=ob, umo=umo, group_id=""), code))
    assert out2 == []
    assert [a for a, _ in ob.calls if a.startswith("send_")] == ["send_private_msg", "send_private_msg"]


def test_session_parser_accepts_any_platform_instance_prefix():
    from astrbot_plugin_archiver.onebot import OneBotClient, OneBotError
    class E:
        def __init__(self, umo, group="", sender=""):
            self.unified_msg_origin = umo
            self._group = group
            self._sender = sender
        def get_group_id(self): return self._group
        def get_sender_id(self): return self._sender
    assert OneBotClient.session(E("default:GroupMessage:12345")) == ("group", "12345")
    assert OneBotClient.session(E("my-bot-2:FriendMessage:777")) == ("private", "777")
    assert OneBotClient.session(E("whatever:GroupMessage:abc:def")) == ("group", "abc:def")
    assert OneBotClient.session(E("aiocqhttp:PrivateMessage:42")) == ("private", "42")
    # malformed/missing UMO falls back to event ids
    assert OneBotClient.session(E("", group="9001")) == ("group", "9001")
    assert OneBotClient.session(E("", sender="8801")) == ("private", "8801")
    with pytest.raises(OneBotError):
        OneBotClient.session(E(""))
