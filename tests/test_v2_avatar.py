"""新保存的合并转发：头像抓取（尽力而为）、带头像长图渲染与旧式快照转发并存。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json

import pytest
from PIL import Image as PILImage

from astrbot_plugin_archiver import avatars as avatars_mod
from astrbot_plugin_archiver.avatars import collect_avatar_ids, fetch_avatars
from astrbot_plugin_archiver.render import (
    RenderError, probe_image, render_archive,
)
from astrbot_plugin_archiver.service import ArchiveError
from astrbot_plugin_archiver.forward import build_forward_release

from conftest import UMO_GROUP
from v2_helpers import (
    OneBot, archive_png, make_raw, make_service, png_bytes, reply_event, run,
    save_old_forward,
)


def avatar_png(size=(48, 48), color=(20, 180, 60)):
    return png_bytes(size, color)


def _forward_doc(id_="a" * 32, children=None, content=None, sender=None, timestamp=100):
    return {
        "kind": "forward", "id": id_,
        "sender": sender or {"id": "1", "name": "合并转发"},
        "timestamp": timestamp,
        "children": children if children is not None else [
            {"sender": {"id": "30001", "name": "甲"}, "timestamp": 1757800000,
             "content": [{"type": "text", "text": "第一条发言"}]},
            {"sender": {"id": "30002", "name": "乙"}, "timestamp": 1757800001,
             "content": [{"type": "text", "text": "第二条发言"}]},
        ],
        "content": content or [],
    }


def _forward_ob(mid="fmsg", nodes=None):
    nodes = nodes if nodes is not None else [
        {"type": "node", "data": {"user_id": "30001", "nickname": "甲", "time": 1757800000,
                                  "content": [{"type": "text", "data": {"text": "第一条发言"}}]}},
        {"type": "node", "data": {"user_id": "30002", "nickname": "乙", "time": 1757800001,
                                  "content": [{"type": "text", "data": {"text": "第二条发言"}}]}},
    ]
    msg = {"message_id": mid, "sender": {"user_id": "20001", "nickname": "外层"},
           "message": [{"type": "forward", "data": {"id": "top"}}], "time": 99}
    return OneBot({mid: msg}, {"top": {"messages": nodes}})


def _count_pixels(png: bytes, rgb: tuple[int, int, int], tolerance: int = 12) -> int:
    with PILImage.open(io.BytesIO(png)) as im:
        im = im.convert("RGB")
        raw = im.tobytes()
        count = 0
        for i in range(0, len(raw), 3):
            r, g, b = raw[i], raw[i + 1], raw[i + 2]
            if (abs(r - rgb[0]) <= tolerance and abs(g - rgb[1]) <= tolerance
                    and abs(b - rgb[2]) <= tolerance):
                count += 1
        return count


def _avatar_marker(color=(20, 180, 60)):
    """明显的头像底图：整块纯色，便于在结果中按颜色确认确实画进去了。"""
    return avatar_png((48, 48), color)


def test_collect_avatar_ids_nested_and_skips_non_numeric():
    doc = _forward_doc(children=[
        {"sender": {"id": "30001", "name": "甲"}, "timestamp": 1, "content": [
            {"type": "text", "text": "a"},
            {"type": "forward", "children": [
                {"sender": {"id": "39999", "name": "内"}, "timestamp": 2,
                 "content": [{"type": "text", "text": "b"}]},
                {"sender": {"id": "bot", "name": "非数字"}, "timestamp": 3,
                 "content": [{"type": "text", "text": "c"}]},
                {"sender": {"id": "0", "name": "零"}, "timestamp": 4,
                 "content": [{"type": "text", "text": "d"}]},
            ]},
        ]},
        {"sender": {"id": "30001", "name": "甲重复"}, "timestamp": 5, "content": []},
        {"sender": {"id": "30002", "name": "乙"}, "timestamp": 6, "content": []},
    ])
    assert collect_avatar_ids(doc) == ["30001", "39999", "30002"]


def test_fetch_avatars_partial_failure_and_invalid_bytes_dropped():
    doc = _forward_doc(children=[
        {"sender": {"id": "30001", "name": "甲"}, "timestamp": 1, "content": []},
        {"sender": {"id": "30002", "name": "乙"}, "timestamp": 2, "content": []},
        {"sender": {"id": "30003", "name": "丙"}, "timestamp": 3, "content": []},
    ])

    async def download(uin):
        if uin == "30001":
            return _avatar_marker()
        if uin == "30002":
            raise RuntimeError("network down")
        return b"not an image"

    got = run(fetch_avatars(doc, download=download))
    assert set(got) == {"30001"}
    assert got["30001"].startswith(b"\x89PNG")


def test_fetch_avatars_no_ids_makes_no_downloads():
    calls = []

    async def download(uin):
        calls.append(uin)
        return _avatar_marker()

    assert run(fetch_avatars({"kind": "forward", "children": []}, download=download)) == {}
    assert calls == []


def test_fetch_avatars_stops_waiting_at_total_timeout(monkeypatch):
    import time as _time

    monkeypatch.setattr(avatars_mod, "AVATAR_TOTAL_TIMEOUT", 0.15)

    async def slow(uin, **kwargs):
        if uin == "30001":
            return _avatar_marker()
        await asyncio.sleep(5)
        return _avatar_marker()

    monkeypatch.setattr(avatars_mod, "download_avatar", slow)
    started = _time.monotonic()
    got = run(fetch_avatars(_forward_doc()))
    elapsed = _time.monotonic() - started
    assert set(got) == {"30001"}
    assert elapsed < 2.0


def test_fetch_avatars_uses_default_downloader(monkeypatch):
    seen = []

    async def fake_download(uin, **kwargs):
        seen.append((uin, kwargs))
        return _avatar_marker()

    monkeypatch.setattr(avatars_mod, "download_avatar", fake_download)
    got = run(fetch_avatars(_forward_doc()))
    assert list(got) == ["30001", "30002"]
    assert [s[0] for s in seen] == ["30001", "30002"]


def test_render_forward_with_avatars_draws_them_at_both_children():
    green = (20, 180, 60)
    doc = _forward_doc(sender={"id": "9000", "name": "外层机器人"})
    png = render_archive(doc, {}, avatars={"30001": _avatar_marker(green),
                                           "30002": _avatar_marker(green)}).png
    # 两张 46px 头像圆形面积约 2*1660 px；颜色容差下应能数到足够多绿色像素。
    assert _count_pixels(png, green) > 1500
    assert probe_image(png).width == 720


def test_render_forward_without_avatars_has_placeholders_no_avatar_color():
    green = (20, 180, 60)
    doc = _forward_doc()
    with_avatars = render_archive(doc, {}, avatars={"30001": _avatar_marker(green),
                                                    "30002": _avatar_marker(green)}).png
    placeholders = render_archive(doc, {}).png
    # 无头像参数（旧调用）与全占位（抓取失败）都是占位样式，且与真实头像结果不同。
    no_map = render_archive(doc, {}, avatars={}).png
    assert placeholders != with_avatars
    assert _count_pixels(placeholders, green) == 0
    # 旧调用不带 avatars 时不绘制任何头像；全占位模式左侧留出头像列且无绿色头像。
    assert _count_pixels(no_map, green) == 0
    assert placeholders != no_map
    assert probe_image(placeholders).width == 720


def test_render_nested_forward_children_get_avatars():
    blue = (30, 80, 220)
    yellow = (240, 200, 10)
    doc = _forward_doc(children=[
        {"sender": {"id": "30001", "name": "甲"}, "timestamp": 1, "content": [
            {"type": "text", "text": "外层"},
            {"type": "forward", "children": [
                {"sender": {"id": "30002", "name": "乙"}, "timestamp": 2,
                 "content": [{"type": "text", "text": "内层"}]},
            ]},
        ]},
    ])
    png = render_archive(doc, {}, avatars={"30001": _avatar_marker(blue),
                                           "30002": _avatar_marker(yellow)}).png
    assert _count_pixels(png, blue) > 500
    assert _count_pixels(png, yellow) > 500


def test_render_corrupt_avatar_bytes_fall_back_to_placeholder():
    doc = _forward_doc(children=[
        {"sender": {"id": "30001", "name": "甲"}, "timestamp": 1, "content": [{"type": "text", "text": "x"}]},
    ])
    ok_png = render_archive(doc, {}, avatars={"30001": _avatar_marker()}).png
    bad_png = render_archive(doc, {}, avatars={"30001": b"not an image"}).png
    assert bad_png.startswith(b"\x89PNG") and bad_png != ok_png
    assert _count_pixels(bad_png, (20, 180, 60)) == 0


def test_service_archive_forward_fetches_avatars_and_renders_them(storage, monkeypatch):
    green = (20, 180, 60)

    async def fake_download(uin, **kwargs):
        return _avatar_marker(green)

    monkeypatch.setattr(avatars_mod, "download_avatar", fake_download)
    svc, _ = make_service(storage)
    ob = _forward_ob()
    out = archive_png(svc, mid="fmsg", onebot=ob)
    rec = storage.get_archive(out["id"])
    assert rec.status == "ready" and rec.doc["kind"] == "forward"
    assert len(storage.release(rec.id)) == 1
    assert storage.get_forward_release(rec.id) is None
    png = storage.release_paths(rec.id)[0].read_bytes()
    assert _count_pixels(png, green) > 1500
    sends = [c for c in ob.calls if c[0].startswith("send_")]
    assert [s[0] for s in sends] == ["send_group_msg"]
    # 预览发送的就是本地固化的同一张 PNG。
    assert base64.b64decode(sends[0][1]["message"][0]["data"]["file"][9:]) == png


def test_service_archive_forward_saves_even_when_avatar_fetch_fails(storage, monkeypatch):
    async def boom(uin, **kwargs):
        raise RuntimeError("avatar host unreachable")

    monkeypatch.setattr(avatars_mod, "download_avatar", boom)
    svc, _ = make_service(storage)
    ob = _forward_ob()
    out = archive_png(svc, mid="fmsg", onebot=ob)
    rec = storage.get_archive(out["id"])
    assert rec.status == "ready" and out["preview_sent"] is True
    assert len(storage.release(rec.id)) == 1
    assert storage.release_paths(rec.id)[0].read_bytes().startswith(b"\x89PNG")
    sends = [c for c in ob.calls if c[0].startswith("send_")]
    assert [s[0] for s in sends] == ["send_group_msg"]


def test_service_archive_forward_render_error_cleans_up(storage, monkeypatch):
    import astrbot_plugin_archiver.service as service_mod

    def boom(*a, **k):
        raise RenderError("渲染坏了")

    monkeypatch.setattr(service_mod, "render_archive", boom)
    svc, _ = make_service(storage)
    ob = _forward_ob()
    with pytest.raises(ArchiveError) as e:
        archive_png(svc, mid="fmsg", onebot=ob)
    assert "生成存档图片失败" in str(e.value)
    with storage._db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM v2_archives").fetchone()[0] == 0
    assert not list((storage._base_dir / "v2" / "rendered").glob("*.png"))


def test_old_snapshot_forward_still_sends_forward_unchanged(storage):
    """旧式冻结快照转发继续按合并转发发送；发送不改写快照，也不走图片。"""
    svc, _ = make_service(storage)
    doc = _forward_doc(children=[
        {"sender": {"id": "30001", "name": "甲"}, "timestamp": 1,
         "content": [{"type": "text", "text": "旧快照内容"}]},
    ])
    aid, payload = save_old_forward(storage, doc)
    rec = storage.get_archive(aid)
    assert rec.status == "ready"
    ob = OneBot({})
    before = json.dumps(storage.get_forward_release(aid), ensure_ascii=False, sort_keys=True)
    sent = run(svc.send_archive(reply_event(reply_id="x", onebot=ob), rec))
    assert sent
    assert [c[0] for c in ob.calls] == ["send_group_forward_msg"]
    nodes = ob.calls[0][1]["messages"]
    assert nodes[0]["data"]["nickname"] == "甲" and nodes[-1]["data"]["nickname"] == "语录档案"
    assert nodes[-1]["data"]["user_id"] == "9000"
    # 快照（含信息节点 sender_id=""）在发送后保持不变。
    after = json.dumps(storage.get_forward_release(aid), ensure_ascii=False, sort_keys=True)
    assert before == after


def test_old_snapshot_legacy_rebuild_still_builds_forward_snapshot(storage):
    svc, _ = make_service(storage)
    Quote = __import__("astrbot_plugin_archiver.models", fromlist=["Quote"]).Quote
    doc_id = "b" * 32
    doc = {"kind": "forward", "id": doc_id, "sender": {"id": "1", "name": "合并转发"},
           "timestamp": 100, "content": [],
           "children": [{"sender": {"id": "22", "name": "旧转发人"}, "timestamp": 50,
                         "content": [{"type": "text", "text": "旧转发文字"}]}]}
    q = Quote(id=doc_id, session=UMO_GROUP, message_id="oldf", sender_id="22",
              sender_name="旧转发人", text="[聊天记录]", forward_nodes=[], archived_at_ts=1.0)
    with storage._db() as conn:
        storage._import_legacy_quote(conn, q)
    with storage._db() as conn:
        conn.execute("UPDATE v2_archives SET doc=? WHERE id=?", (json.dumps(doc, ensure_ascii=False), doc_id))
    updated = run(svc.rebuild_legacy(doc_id))
    assert updated.status == "ready"
    payload = storage.get_forward_release(doc_id)
    assert payload is not None and payload["messages"][0]["sender_name"] == "旧转发人"
    assert storage.release(doc_id) == []
    ob = OneBot({})
    run(svc.send_archive(reply_event(reply_id="x", onebot=ob), updated))
    assert [c[0] for c in ob.calls] == ["send_group_forward_msg"]
