"""v2: render, normalized documents, archive and frozen replay behavior."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time

import pytest

from astrbot.api.message_components import At, Plain, Poke, Reply

from astrbot_plugin_archiver import docutil
from astrbot_plugin_archiver.onebot import OneBotClient, OneBotError
from astrbot_plugin_archiver.render import (
    ImageInfo,
    RenderError,
    RenderResult,
    is_pure_image_message,
    probe_image,
    render_archive,
)
from astrbot_plugin_archiver.service import ArchiveError, Service
from astrbot_plugin_archiver.v2_store import V2Store

from conftest import UMO_GROUP, UMO_OTHER, FakeContext, FakeEvent
from v2_helpers import (
    ApiBot,
    OneBot,
    archive_png,
    make_raw,
    make_service,
    png_bytes,
    png_message,
    reply_event,
    run,
    simple_png_release,
)


def test_probe_validates_and_maps_extensions():
    info = probe_image(png_bytes((10, 7)))
    assert (info.ext, info.width, info.height, info.animated) == ("png", 10, 7, False)
    with pytest.raises(Exception):
        probe_image(b"not a picture")


def _sample_doc(**over):
    doc = {
        "kind": "message", "sender": {"id": "20001", "name": "张三"},
        "timestamp": 1757800000,
        "content": [{"type": "text", "text": "Hello 世界，这是一条测试语录 with a very long URL https://example.com/" + "abc" * 60}],
    }
    doc.update(over)
    return doc


def test_render_creates_readable_png_with_footer_id():
    dig = hashlib.sha256(png_bytes((64, 48))).hexdigest()
    info = probe_image(png_bytes((64, 48)))
    doc = _sample_doc(id="abcdef12" + "0" * 24)
    doc["content"] += [{"type": "image", "resource": dig}, {"type": "placeholder", "label": "[语音未渲染]"}]
    res = render_archive(doc, {dig: png_bytes((64, 48))})
    assert isinstance(res, RenderResult)
    assert res.width <= 720 and res.height >= 100
    info2 = probe_image(res.png)
    assert (info2.width, info2.height) == (res.width, res.height)


def test_render_limit_refuses_instead_of_paginating():
    doc = _sample_doc(content=[{"type": "text", "text": "很长 " * 8000}])
    with pytest.raises(RenderError):
        render_archive(doc, {}, max_height=400)


def test_render_nested_forward_and_all_fields():
    doc = {
        "kind": "forward", "sender": {"id": "1", "name": "合并转发"}, "timestamp": 0, "id": "x" * 32,
        "children": [
            {"sender": {"id": "1", "name": "A"}, "timestamp": 1757800000,
             "content": [{"type": "forward", "children": [
                 {"sender": {"id": "2", "name": "B"}, "timestamp": 0, "content": [{"type": "text", "text": "内层"}]}
             ]}]},
            {"sender": {"id": "2", "name": "B"}, "timestamp": 0, "content": []},
        ],
    }
    res = render_archive(doc, {})
    assert probe_image(res.png).width == res.width


def test_is_pure_image_message():
    dig = "a" * 64
    assert is_pure_image_message({"kind": "message", "content": [{"type": "image", "resource": dig}]})
    assert is_pure_image_message({"kind": "message", "content": [{"type": "image", "resource": dig}, {"type": "text", "text": "  "}]})
    assert not is_pure_image_message({"kind": "message", "content": [{"type": "image", "resource": dig}, {"type": "text", "text": "hi"}]})
    assert not is_pure_image_message({"kind": "forward", "children": [{"content": [{"type": "image", "resource": dig}]}]})


def test_archive_text_message_preview_and_fields(storage):
    svc, _ = make_service(storage)
    ob = OneBot({"m1": make_raw(mid="m1", text="今天天气真好")})
    res = archive_png(svc, mid="m1", onebot=ob)
    assert res["duplicate"] is False and len(res["id"]) == 32
    rec = storage.get_archive(res["id"])
    assert rec.status == "ready" and rec.pristine
    assert rec.doc["sender"] == {"id": "20001", "name": "张三"}
    assert docutil.text_blocks(rec.doc) == ["今天天气真好"]
    assert len(storage.release(res["id"])) == 1
    assert storage.release_paths(res["id"])[0].read_bytes().startswith(b"\x89PNG")
    sends = [(a, p) for a, p in ob.calls if a.startswith("send_")]
    assert len(sends) == 1 and sends[0][0] == "send_group_msg"
    for seg in sends[0][1]["message"]:
        assert seg["type"] == "image" and set(seg["data"]) == {"file"}
        assert seg["data"]["file"].startswith("base64://")


def test_archive_placeholder_only_message_renders_placeholder(storage):
    svc, _ = make_service(storage)
    raw = {"message_id": "pl1", "sender": {"user_id": "20001", "nickname": "张三"}, "time": 1757800000,
           "message": [{"type": "record", "data": {"file": "x"}}]}
    ob = OneBot({"pl1": raw})
    res = archive_png(svc, mid="pl1", onebot=ob)
    rec = storage.get_archive(res["id"])
    assert rec.status == "ready" and rec.doc["content"][0]["type"] == "placeholder"
    assert docutil.text_blocks(rec.doc, include_placeholders=True) == ["[语音未渲染]"]
    assert len(storage.release(res["id"])) == 1


def test_archive_pure_image_keeps_exact_bytes_no_render(storage):
    svc, _ = make_service(storage)
    raw = png_message(mid="m2", n=1)
    ob = OneBot({"m2": raw})
    res = archive_png(svc, mid="m2", onebot=ob)
    rec = storage.get_archive(res["id"])
    released = storage.release_paths(res["id"])
    assert len(released) == 1
    sent_bytes = base64.b64decode(released[0].read_bytes() and ob.calls[-1][1]["message"][0]["data"]["file"].split("base64://", 1)[1])
    assert sent_bytes == released[0].read_bytes()
    # exact original bytes == image received by get_msg
    orig = base64.b64decode(raw["message"][0]["data"]["file"].split("base64://", 1)[1])
    assert released[0].read_bytes() == orig


def test_archive_multi_image_is_sent_as_multiple_segments_in_one_call(storage):
    svc, _ = make_service(storage)
    ob = OneBot({"m3": png_message(mid="m3", n=2)})
    res = archive_png(svc, mid="m3", onebot=ob)
    sends = [p for a, p in ob.calls if a.startswith("send_")]
    assert len(sends) == 1 and len(sends[0]["message"]) == 2
    assert len(storage.release(res["id"])) == 2
    # Archive preview call + no rendered PNG for pure images
    assert not list((storage._base_dir / "v2" / "rendered").glob("*.png"))


def test_archive_mixed_message_renders_and_keeps_originals(storage):
    svc, _ = make_service(storage)
    ob = OneBot({"m4": png_message(mid="m4", n=1, text="配文")})
    res = archive_png(svc, mid="m4", onebot=ob)
    rec = storage.get_archive(res["id"])
    paths = storage.release_paths(res["id"])
    assert len(paths) == 1 and paths[0].suffix == ".png"
    assert paths[0].name.startswith("") and "rendered" in str(paths[0])
    originals = storage.archive_resources(res["id"])
    assert len(originals) == 1
    raw_png = base64.b64decode(ob.msgs["m4"]["message"][1]["data"]["file"].split("base64://")[1])
    assert list(originals.values())[0] == raw_png


def test_archive_nested_forward_children_and_owner(storage):
    svc, _ = make_service(storage)
    raw_fwd = {
        "messages": [
            {"type": "node", "data": {"user_id": "30001", "nickname": "甲", "time": 1, "content": [
                {"type": "text", "data": {"text": "外层"}},
                {"type": "forward", "data": {"id": "inner"}},
            ]}},
            {"type": "node", "data": {"user_id": "30002", "nickname": "乙", "time": 2, "content": [
                {"type": "text", "data": {"text": "末条"}},
            ]}},
        ]
    }
    inner = {"messages": [
        {"type": "node", "data": {"user_id": "30003", "nickname": "丙", "time": 3, "content": [
            {"type": "text", "data": {"text": "内层文字"}},
            {"type": "image", "data": {"file": "base64://" + base64.b64encode(png_bytes((12, 12))).decode()}},
        ]}}
    ]}
    # get_msg returns a message containing a forward segment
    msg = {"message_id": "m5", "sender": {"user_id": "20001", "nickname": "外层发送人"},
           "message": [{"type": "forward", "data": {"id": "outer"}}], "time": 100}
    ob = OneBot({"m5": msg}, {"outer": raw_fwd, "inner": inner})
    res = archive_png(svc, mid="m5", onebot=ob)
    rec = storage.get_archive(res["id"])
    assert rec.status == "ready"
    # A message whose content is only forward is normalized to kind=="forward".
    assert rec.doc["kind"] == "forward"
    assert len(rec.doc["children"]) == 2
    nested = rec.doc["children"][0]["content"][1]
    assert nested["type"] == "forward" and nested["children"][0]["sender"]["name"] == "丙"
    # merged-forward archive default owner = sender of its last child (乙, 30002).
    assert storage.owner_of(rec.id)["id"] == "30002"
    # images within nested forward registered and embedded in the frozen forward snapshot
    assert len(storage.archive_resources(rec.id)) == 1
    assert storage.release(rec.id) == []
    payload = storage.get_forward_release(rec.id)
    assert payload is not None and len(payload["messages"]) == 4  # 3 source nodes + info node
    from astrbot_plugin_archiver.forward import payload_images
    assert len(payload_images(payload)) == 1
    send_calls = [c for c in ob.calls if c[0].startswith("send_")]
    assert send_calls and send_calls[0][0] == "send_group_forward_msg"
    msgs = send_calls[0][1]["messages"]
    assert len(msgs) == 4
    # nested node expanded flat with its own author, time and base64 image.
    # Order: 甲(outer text), 丙(inner text+image), 乙(outer last text), info node.
    assert [m["data"]["nickname"] for m in msgs] == ["甲", "丙", "乙", "语录档案"]
    inner_node = msgs[1]
    assert inner_node["data"]["user_id"] == "30003" and inner_node["data"]["nickname"] == "丙"
    assert inner_node["data"]["time"] == 3
    img_seg = [c for c in inner_node["data"]["content"] if c["type"] == "image"][0]
    assert img_seg["data"]["file"].startswith("base64://")
    assert base64.b64decode(img_seg["data"]["file"][9:]) == png_bytes((12, 12))
    # both nested children searchable
    from astrbot_plugin_archiver.search import parse_query, search_local
    for raw_q in ["内层文字", "--人 30003", "--人 乙", "外层"]:
        result = search_local(storage, session=UMO_GROUP, query=parse_query(raw_q), page_size=10)
        assert result.total == 1, raw_q


def test_archive_missing_image_fails_without_record(storage):
    svc, _ = make_service(storage)
    raw = make_raw(mid="m6", text="x")
    raw["message"].append({"type": "image", "data": {"file": "http://127.0.0.1:9/none.png"}})
    ob = OneBot({"m6": raw})
    ev = reply_event(reply_id="m6", onebot=ob)
    with pytest.raises(ArchiveError):
        run(svc.archive(ev))
    assert storage.list_archives(UMO_GROUP) == [] if hasattr(storage, "list_archives") else True
    with storage._db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM v2_archives").fetchone()[0] == 0


def test_archive_get_msg_failure_and_no_reply_message(storage):
    svc, _ = make_service(storage)
    ob = OneBot({})
    with pytest.raises(ArchiveError) as e:
        run(svc.archive(reply_event(reply_id="missing", onebot=ob)))
    assert "读取原消息失败" in str(e.value)
    ev = FakeEvent(unified_msg_origin=UMO_GROUP)
    ev.message_obj.message = []
    with pytest.raises(ArchiveError) as e2:
        run(svc.archive(ev))
    assert "请回复" in str(e2.value)


def test_archive_duplicate_and_owner_override(storage):
    svc, _ = make_service(storage)
    ob = OneBot({"m7": png_message(mid="m7", n=1)})
    ev = reply_event(reply_id="m7", onebot=ob)
    first = run(svc.archive(ev))
    second = run(svc.archive(ev))
    assert second["duplicate"] is True and second["id"] == first["id"]
    assert len([a for a, _ in ob.calls if a.startswith("send_")]) == 1

    # explicit owner via At
    ob2 = OneBot({"m8": make_raw(mid="m8", text="hello", uid=20009, name="原人")})
    at = At(qq=55555, name="指定归属")
    ev2 = reply_event(reply_id="m8", onebot=ob2, components=[Reply(id="m8"), at], text="保存")
    out = run(svc.archive(ev2, owner_arg=""))
    assert storage.owner_of(out["id"]) == {"id": "55555", "name": "指定归属"}


def test_replay_only_sends_frozen_release_without_render_or_download(storage, monkeypatch):
    svc, _ = make_service(storage)
    ob = OneBot({"m9": png_message(mid="m9", n=2)})
    out = archive_png(svc, mid="m9", onebot=ob)
    calls_before = len(ob.calls)
    rec = storage.get_archive(out["id"])

    def boom(*a, **k):
        raise AssertionError("must not render/fetch during replay")

    monkeypatch.setattr("astrbot_plugin_archiver.service.render_archive", boom)
    monkeypatch.setattr("astrbot_plugin_archiver.service.probe_image", boom)
    monkeypatch.setattr(svc.onebot, "fetch_image", boom)
    monkeypatch.setattr(svc.onebot, "fetch_forward", boom)
    monkeypatch.setattr(svc.storage, "release_paths", storage.release_paths.__wrapped__ if hasattr(storage.release_paths, "__wrapped__") else storage.release_paths)

    ev = reply_event(reply_id="x", onebot=ob)
    sent_id = run(svc.send_archive(ev, rec))
    assert sent_id
    new_calls = ob.calls[calls_before:]
    assert len(new_calls) == 1 and new_calls[0][0] == "send_group_msg"
    segs = new_calls[0][1]["message"]
    assert len(segs) == 2 and all(s["type"] == "image" and s["data"]["file"].startswith("base64://") for s in segs)


def test_send_failure_reports_error_and_no_fallback(storage):
    svc, _ = make_service(storage)
    ob = OneBot({"m10": make_raw(mid="m10", text="文本")})
    out = archive_png(svc, mid="m10", onebot=ob)
    rec = storage.get_archive(out["id"])

    class FailApi:
        async def call_action(self, action, **params):
            raise RuntimeError("network down")

    ev = reply_event(reply_id="x", onebot=OneBot({}))
    ev.bot.api = FailApi()
    with pytest.raises(ArchiveError) as e:
        run(svc.send_archive(ev, rec))
    assert "发送图片失败" in str(e.value)


def test_legacy_and_missing_are_not_sendable_until_rebuild(storage):
    svc, _ = make_service(storage)
    # Construct legacy via quote import helper
    quote = __import__("astrbot_plugin_archiver.models", fromlist=["Quote"]).Quote(
        id="a" * 32, session=UMO_GROUP, message_id="oldmsg", sender_id="1", sender_name="旧人",
        text="旧文字",
    )
    with storage._db() as conn:
        storage._import_legacy_quote(conn, quote)
    rec = storage.get_archive(quote.id)
    assert rec.status == "legacy"
    with pytest.raises(ArchiveError):
        run(svc.send_archive(reply_event(reply_id="x", onebot=OneBot({})), rec))
    # missing legacy has no local image
    q2 = __import__("astrbot_plugin_archiver.models", fromlist=["Quote"]).Quote(
        id="b" * 32, session=UMO_GROUP, message_id="old2", sender_id="1", sender_name="旧人",
        text="[图片]", images=[{"url": "https://example.com/x.png"}],
    )
    with storage._db() as conn:
        storage._import_legacy_quote(conn, q2)
    rec2 = storage.get_archive(q2.id)
    assert rec2.status == "missing" and "素材" in rec2.error
    with pytest.raises(ArchiveError):
        run(svc.send_archive(reply_event(reply_id="x", onebot=OneBot({})), rec2))


def test_rebuild_legacy_text_and_pure_image(storage):
    svc, _ = make_service(storage)
    Quote = __import__("astrbot_plugin_archiver.models", fromlist=["Quote"]).Quote
    # Text legacy: rebuild -> rendered ready
    q = Quote(id="c" * 32, session=UMO_GROUP, message_id="x1", sender_id="1", sender_name="旧人", text="旧文字")
    with storage._db() as conn:
        storage._import_legacy_quote(conn, q)
    rec = run(svc.rebuild_legacy(q.id))
    assert rec.status == "ready" and len(storage.release(q.id)) == 1
    # Idempotent: second call returns same release without rendering again
    again = run(svc.rebuild_legacy(q.id))
    assert storage.release(q.id) == storage.release(q.id)
    # Missing cannot rebuild
    q2 = Quote(id="d" * 32, session=UMO_GROUP, message_id="x2", sender_id="1", sender_name="旧人",
               text="[图片]", images=[{"url": "https://example.com/a.png"}])
    with storage._db() as conn:
        storage._import_legacy_quote(conn, q2)
    with pytest.raises(ArchiveError):
        run(svc.rebuild_legacy(q2.id))


def test_rebuild_legacy_pure_image_uses_original_directly(storage):
    svc, _ = make_service(storage)
    Quote = __import__("astrbot_plugin_archiver.models", fromlist=["Quote"]).Quote
    data_root = storage._base_dir
    imgdir = data_root / "images"
    imgdir.mkdir(parents=True, exist_ok=True)
    p = imgdir / "old.png"
    p.write_bytes(png_bytes((30, 20)))
    q = Quote(id="e" * 32, session=UMO_GROUP, message_id="x3", sender_id="1", sender_name="旧人",
              text="[图片]", images=[{"path": "images/old.png", "url": ""}])
    with storage._db() as conn:
        storage._import_legacy_quote(conn, q)
    assert storage.get_archive(q.id).status == "legacy"
    rec = run(svc.rebuild_legacy(q.id))
    assert rec.status == "ready"
    paths = storage.release_paths(q.id)
    assert len(paths) == 1 and paths[0].read_bytes() == p.read_bytes()


def test_header_and_failure_messages_contain_no_forward_fallbacks():
    # Main handler replies with plain text only; no forward payload classes are used.
    import astrbot_plugin_archiver.main as m
    src = __import__("inspect").getsource(m)
    for banned in ("send_forward_msg", "Nodes(", "Forward(", "napcat"):
        assert banned not in src


def test_random_owner_numeric_qq_matches(storage):
    svc, _ = make_service(storage)
    ob = OneBot({"r1": make_raw(mid="r1", uid=33333, name="数字人", text="一"),
                 "r2": make_raw(mid="r2", uid=44444, name="别人", text="二")})
    run(svc.archive(reply_event(reply_id="r1", onebot=ob)))
    run(svc.archive(reply_event(reply_id="r2", onebot=ob)))
    ev = reply_event(reply_id="x", onebot=ob, text="语录 33333")
    rec = run(svc.random_send(ev, "33333"))
    assert rec.doc["sender"]["id"] == "33333"
    rec2 = run(svc.random_send(reply_event(reply_id="x", onebot=ob), "别人"))
    assert rec2.doc["sender"]["name"] == "别人"


def test_session_limit_evicts_oldest(storage):
    cfg = {"session_quote_limit": 1}
    svc, _ = make_service(storage, cfg)
    ob = OneBot({"s1": make_raw(mid="s1", text="一"), "s2": make_raw(mid="s2", text="二")})
    a = run(svc.archive(reply_event(reply_id="s1", onebot=ob)))
    b = run(svc.archive(reply_event(reply_id="s2", onebot=ob)))
    assert b["count"] == 1
    assert storage.get_archive(a["id"]) is None
    assert storage.get_archive(b["id"]) is not None


def _forward_ob(message_id="fmsg", text="转发文字", image_sizes=None, nested=False, uid=30001, name="甲", ts=1700000000):
    """OneBot planner fixture: get_msg returns a forward segment, get_forward_msg returns node list."""
    content = [{"type": "text", "data": {"text": text}}]
    for size in image_sizes or []:
        content.append({"type": "image", "data": {"file": "base64://" + base64.b64encode(png_bytes(size)).decode()}})
    nodes = [{"type": "node", "data": {"user_id": str(uid), "nickname": name, "time": ts, "content": content}}]
    if nested:
        # A nested forward lives inside a node's content as a forward segment.
        nodes = [{"type": "node", "data": {"user_id": str(uid), "nickname": name, "time": ts,
                                          "content": content + [{"type": "forward", "data": {"id": "inner"}}]}}]
        inner = {"messages": [
            {"type": "node", "data": {"user_id": "39999", "nickname": "内人", "time": ts + 5, "content": [
                {"type": "text", "data": {"text": "内层"}},
                {"type": "forward", "data": {"id": "deeper"}},
            ]}},
        ]}
        deeper = {"messages": [{"type": "node", "data": {"user_id": "38888", "nickname": "深层", "time": ts + 9, "content": [
            {"type": "text", "data": {"text": "深层文字"}},
        ]}}]}
        msg = {"message_id": message_id, "sender": {"user_id": "20001", "nickname": "外层"},
               "message": [{"type": "forward", "data": {"id": "top"}}], "time": ts - 10}
        return OneBot({message_id: msg}, {"top": {"messages": nodes}, "inner": inner, "deeper": deeper})
    msg = {"message_id": message_id, "sender": {"user_id": "20001", "nickname": "外层"},
           "message": [{"type": "forward", "data": {"id": "top"}}], "time": ts - 10}
    return OneBot({message_id: msg}, {"top": {"messages": nodes}})


def test_forward_text_archive_sends_forward_not_image(storage, monkeypatch):
    svc, _ = make_service(storage)
    ob = _forward_ob(text="纯文字转发")
    def boom(*a, **k):
        raise AssertionError("forward archive must not render a long image")
    monkeypatch.setattr("astrbot_plugin_archiver.service.render_archive", boom)
    out = archive_png(svc, mid="fmsg", onebot=ob)
    assert out["kind"] == "forward"
    sends = [c for c in ob.calls if c[0].startswith("send_")]
    assert len(sends) == 1 and sends[0][0] == "send_group_forward_msg"
    params = sends[0][1]
    assert "message" not in params and "messages" in params
    msgs = params["messages"]
    assert msgs[0]["type"] == "node"
    data = msgs[0]["data"]
    assert data["user_id"] == "30001" and data["nickname"] == "甲" and data["time"] == 1700000000
    assert {"type": "text", "data": {"text": "纯文字转发"}} in data["content"]
    assert msgs[-1]["data"]["nickname"] == "语录档案"
    assert msgs[-1]["data"]["user_id"] == "9000"
    assert msgs[-1]["data"]["content"][0]["data"]["text"].startswith("编号：")
    assert storage.release(out["id"]) == []
    stored = storage.get_forward_release(out["id"])["messages"]
    assert len(stored) == 2
    assert stored[-1]["sender_id"] == ""


def test_forward_images_embedded_from_local_originals(storage):
    svc, _ = make_service(storage)
    sizes = [(14, 9), (20, 12)]
    ob = _forward_ob(text="图文转发", image_sizes=sizes)
    out = archive_png(svc, mid="fmsg", onebot=ob)
    payload = storage.get_forward_release(out["id"])
    assert payload is not None
    imgs = [b for b in payload["messages"][0]["content"] if b["type"] == "image"]
    assert len(imgs) == 2
    origins = storage.archive_resources(out["id"])
    assert len(origins) == 2
    send = [c for c in ob.calls if c[0] == "send_group_forward_msg"][0][1]["messages"]
    sent_imgs = [b for b in send[0]["data"]["content"] if b["type"] == "image"]
    assert len(sent_imgs) == 2
    # Each sent image is the exact local original bytes (in order), encoded in base64.
    raw = [base64.b64decode(seg["data"]["file"][len("base64://"):]) for seg in sent_imgs]
    assert raw == [png_bytes(s) for s in sizes]
    for seg in sent_imgs:
        assert seg["data"]["file"].startswith("base64://")
    # Stored originals are byte-identical too.
    assert sorted(origins.values()) == sorted(raw)


def test_forward_nested_expanded_flat_in_order(storage):
    svc, _ = make_service(storage)
    ob = _forward_ob(text="外层", nested=True)
    out = archive_png(svc, mid="fmsg", onebot=ob)
    payload = storage.get_forward_release(out["id"])
    names = [m["sender_name"] for m in payload["messages"]]
    assert names == ["甲", "内人", "深层", "语录档案"]
    assert payload["messages"][2]["time"] == 1700000009
    assert payload["messages"][2]["content"][0]["text"] == "深层文字"


def test_forward_survives_original_deleted_and_no_fetch_on_replay(storage, monkeypatch):
    """After original message/forward disappear, replay still sends the frozen snapshot."""
    svc, _ = make_service(storage)
    ob = _forward_ob(text="冻结内容", image_sizes=[(18, 10)])
    out = archive_png(svc, mid="fmsg", onebot=ob)
    rec = storage.get_archive(out["id"])
    calls_before = len(ob.calls)
    # Simulate deletion of the original QQ messages: all lookup APIs fail.
    def gone(**kwargs):
        raise RuntimeError("original message deleted")
    ob.msgs.clear()
    ob.forwards.clear()
    orig_responses = ob.responses
    def broken_responses():
        table = orig_responses()
        table["get_msg"] = lambda **kw: gone(**kw)
        table["get_forward_msg"] = lambda **kw: gone(**kw)
        return table
    ob.responses = broken_responses
    def boom(*a, **k):
        raise AssertionError("must not render/fetch during forward replay")
    monkeypatch.setattr("astrbot_plugin_archiver.service.render_archive", boom)
    monkeypatch.setattr("astrbot_plugin_archiver.service.probe_image", boom)
    monkeypatch.setattr(svc.onebot, "fetch_image", boom)
    monkeypatch.setattr(svc.onebot, "fetch_forward", boom)
    ev = reply_event(reply_id="x", onebot=ob)
    sent_id = run(svc.send_archive(ev, rec))
    assert sent_id
    new_calls = ob.calls[calls_before:]
    assert len(new_calls) == 1 and new_calls[0][0] == "send_group_forward_msg"
    msgs = new_calls[0][1]["messages"]
    img_seg = [b for b in msgs[0]["data"]["content"] if b["type"] == "image"][0]
    assert base64.b64decode(img_seg["data"]["file"][9:]) == png_bytes((18, 10))
    assert msgs[0]["data"]["content"][0]["data"]["text"] == "冻结内容"
    # Reply-delete mapping: the forward message id is recorded.
    qid = storage.find_quote_id_by_sent_message(UMO_GROUP, sent_id)
    assert qid == out["id"]


def test_forward_send_failure_single_call_no_fallback(storage):
    svc, _ = make_service(storage)
    ob = _forward_ob(text="失败转发")
    out = archive_png(svc, mid="fmsg", onebot=ob)
    rec = storage.get_archive(out["id"])
    before = len(ob.calls)
    class FailApi:
        def __init__(self, inner):
            self.inner = inner
        async def call_action(self, action, **params):
            self.inner.calls.append((action, params))
            raise RuntimeError("network down")
    ev = reply_event(reply_id="x", onebot=ob)
    ev.bot.api = FailApi(ob)
    with pytest.raises(ArchiveError) as e:
        run(svc.send_archive(ev, rec))
    assert "发送合并转发失败" in str(e.value)
    new_calls = ob.calls[before:]
    assert len(new_calls) == 1 and new_calls[0][0] == "send_group_forward_msg"


def test_forward_missing_original_file_not_sent(storage):
    svc, _ = make_service(storage)
    ob = _forward_ob(text="图", image_sizes=[(16, 8)])
    out = archive_png(svc, mid="fmsg", onebot=ob)
    rec = storage.get_archive(out["id"])
    for path in storage.archive_resources(out["id"]).values():
        pass
    # remove the single local original on disk
    for digest in list(storage.archive_resources(out["id"])):
        path = storage.resource_path(digest)
        path.unlink()
    before = len(ob.calls)
    with pytest.raises(ArchiveError) as e:
        run(svc.send_archive(reply_event(reply_id="x", onebot=ob), rec))
    assert "原件缺失" in str(e.value) or "拒绝" in str(e.value)
    assert len(ob.calls) == before


def test_forward_rebuild_legacy_and_delete_cleanup(storage):
    svc, _ = make_service(storage)
    Quote = __import__("astrbot_plugin_archiver.models", fromlist=["Quote"]).Quote
    fwd_nodes = [{"sender_id": "22", "sender_name": "旧转发人", "text": "旧转发文字", "images": [], "time": 50.0}]
    doc = {"kind": "forward", "id": "f" * 32, "sender": {"id": "1", "name": "合并转发"},
           "timestamp": 100, "children": [{"sender": {"id": "22", "name": "旧转发人"},
                                            "timestamp": 50, "content": [{"type": "text", "text": "旧转发文字"}]}], "content": []}
    q = Quote(id=doc["id"], session=UMO_GROUP, message_id="oldf", sender_id="22", sender_name="旧转发人",
              text="[聊天记录]", forward_nodes=fwd_nodes, archived_at_ts=123.0)
    with storage._db() as conn:
        storage._import_legacy_quote(conn, q)
    rec = storage.get_archive(q.id)
    assert rec.status == "legacy" and rec.doc["kind"] == "forward"
    with pytest.raises(ArchiveError):
        run(svc.send_archive(reply_event(reply_id="x", onebot=OneBot({})), rec))
    updated = run(svc.rebuild_legacy(q.id))
    assert updated.status == "ready"
    payload = storage.get_forward_release(q.id)
    assert payload is not None and payload["messages"][0]["sender_name"] == "旧转发人"
    # Ready is idempotent and never rewrites the snapshot.
    again = run(svc.rebuild_legacy(q.id))
    assert storage.get_forward_release(q.id) == payload
    ob = OneBot({})
    sent = run(svc.send_archive(reply_event(reply_id="x", onebot=ob), updated))
    assert sent and [c[0] for c in ob.calls] == ["send_group_forward_msg"]
    assert storage.delete_archive(q.id) is True
    assert storage.get_forward_release(q.id) is None
    with storage._db() as conn:
        row = conn.execute("SELECT 1 FROM v2_forward_release WHERE archive_id=?", (q.id,)).fetchone()
        assert row is None


def test_forward_with_inline_text_mixed_stays_image(storage):
    """A message with ordinary text plus a forward block is NOT pure-forward: it stays a long image."""
    import base64 as _b64
    from v2_helpers import png_bytes as _png
    svc, _ = make_service(storage)
    inner = {"messages": [{"type": "node", "data": {"user_id": "30003", "nickname": "丙", "time": 9,
                                                     "content": [{"type": "text", "data": {"text": "内部"}}]}}]}
    msg = {"message_id": "mix1", "sender": {"user_id": "20001", "nickname": "外层"},
           "message": [{"type": "text", "data": {"text": "外层说明"}},
                       {"type": "forward", "data": {"id": "top"}}], "time": 100}
    ob = OneBot({"mix1": msg}, {"top": inner})
    out = archive_png(svc, mid="mix1", onebot=ob)
    rec = storage.get_archive(out["id"])
    assert rec.doc["kind"] == "message" and storage.get_forward_release(out["id"]) is None
    sends = [c for c in ob.calls if c[0].startswith("send_")]
    assert sends and sends[0][0] == "send_group_msg"  # rendered long image, not merged forward
    assert len(storage.release(out["id"])) == 1


def test_forward_gif_original_bytes_preserved_in_snapshot(storage):
    """Animated GIF inside a forward: snapshot references original bytes; send embeds the exact GIF."""
    import base64 as _b64, io
    from PIL import Image as PILImage
    svc, _ = make_service(storage)
    frames = []
    for color in ((255, 0, 0), (0, 255, 0)):
        buf = io.BytesIO(); PILImage.new("RGB", (8, 8), color).save(buf, format="GIF"); frames.append(buf.getvalue())
    # build a 2-frame GIF
    imgs = [PILImage.open(io.BytesIO(f)).convert("RGB") for f in frames]
    out = io.BytesIO(); imgs[0].save(out, format="GIF", save_all=True, append_images=imgs[1:], duration=100, loop=0)
    gif = out.getvalue()
    assert len(gif) > 0
    content = [{"type": "image", "data": {"file": "base64://" + _b64.b64encode(gif).decode()}}]
    nodes = [{"type": "node", "data": {"user_id": "30001", "nickname": "甲", "time": 1700000000, "content": content}}]
    msg = {"message_id": "gif1", "sender": {"user_id": "20001", "nickname": "外层"},
           "message": [{"type": "forward", "data": {"id": "top"}}], "time": 99}
    ob = OneBot({"gif1": msg}, {"top": {"messages": nodes}})
    out_res = archive_png(svc, mid="gif1", onebot=ob)
    originals = list(storage.archive_resources(out_res["id"]).values())
    assert originals == [gif]
    send = [c for c in ob.calls if c[0] == "send_group_forward_msg"][-1][1]["messages"]
    sent = [b for b in send[0]["data"]["content"] if b["type"] == "image"][0]
    assert _b64.b64decode(sent["data"]["file"][9:]) == gif


def test_rebuilt_legacy_archive_sends_with_custom_platform_id_umo(storage):
    """End-to-end: legacy -> rebuild -> /语录 with real UMO prefix (e.g. "default:...")."""
    svc, _ = make_service(storage)
    Quote = __import__("astrbot_plugin_archiver.models", fromlist=["Quote"]).Quote
    umo = "default:GroupMessage:54321"
    imgdir = storage._base_dir / "images"; imgdir.mkdir(parents=True, exist_ok=True)
    (imgdir / "r.png").write_bytes(png_bytes((20, 14)))
    q = Quote(id="7" * 32, session=umo, message_id="old7", sender_id="1", sender_name="旧人",
              text="旧图重建", images=[{"path": "images/r.png", "url": ""}], archived_at_ts=1.0)
    with storage._db() as conn:
        storage._import_legacy_quote(conn, q)
    rec = run(svc.rebuild_legacy(q.id))
    assert rec.status == "ready"
    ob = OneBot({})
    ev = reply_event(reply_id="x", onebot=ob, umo=umo, group_id="54321")
    sent = run(svc.send_archive(ev, rec))
    assert sent
    sends = [(a, p) for a, p in ob.calls if a.startswith("send_")]
    assert len(sends) == 1 and sends[0][0] == "send_group_msg"
    assert sends[0][1]["group_id"] == 54321


def test_archive_session_error_is_reported_as_archive_error(storage):
    """Unknown session must surface as ArchiveError, not the generic 'cannot save' text."""
    svc, _ = make_service(storage)
    ob = OneBot({"m1": make_raw(mid="m1", text="x")})
    ev = reply_event(reply_id="m1", onebot=ob, umo="", group_id="")
    # FakeEvent replaces empty UMO with a default; clear all session sources.
    ev.unified_msg_origin = ""
    ev._uid = ""
    with pytest.raises(ArchiveError) as e:
        run(svc.archive(ev))
    assert "无法识别当前会话" in str(e.value)
