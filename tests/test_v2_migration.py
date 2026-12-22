"""v2 migration/backup/storage invariants + OneBot client + security."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sqlite3
import time

import pytest

from astrbot_plugin_archiver.models import Quote
from astrbot_plugin_archiver.onebot import OneBotClient, OneBotError
from astrbot_plugin_archiver.service import ArchiveError
from astrbot_plugin_archiver.storage import QuoteStorage
from astrbot_plugin_archiver.v2_store import V2Store

from conftest import UMO_GROUP, UMO_OTHER
from v2_helpers import OneBot, make_raw, make_service, png_bytes, reply_event, run


def _v1_storage(tmp_path, quotes):
    """Build a genuine v1 database using QuoteStorage (no v2 tables)."""
    from astrbot.api.star import StarTools
    old = StarTools.get_data_dir
    StarTools.get_data_dir = staticmethod(lambda name: tmp_path / name)
    try:
        st = QuoteStorage("astrbot_plugin_archiver")
        for q in quotes:
            st.add_quote(q.session, q)
        # sent_messages row for migration compatibility
        return st
    finally:
        StarTools.get_data_dir = old


def _v2(tmp_path):
    from astrbot.api.star import StarTools
    old = StarTools.get_data_dir
    StarTools.get_data_dir = staticmethod(lambda name: tmp_path / name)
    try:
        return V2Store("astrbot_plugin_archiver")
    finally:
        StarTools.get_data_dir = old


def _quote(i="a" * 32, **kw):
    d = dict(id=i, session=UMO_GROUP, message_id="m-" + i[:4], sender_id="20001", sender_name="张三",
             text="旧文字 hello", images=[], forward_nodes=[], archived_by="10001",
             archived_by_name="tester", archived_at_ts=1700000000.0)
    d.update(kw)
    return Quote(**d)


def test_migration_backup_taken_before_schema_change_and_old_tables_preserved(tmp_path):
    png = png_bytes((20, 20))
    data_dir = tmp_path / "astrbot_plugin_archiver"
    (data_dir / "images").mkdir(parents=True, exist_ok=True)
    (data_dir / "images" / "a.png").write_bytes(png)
    legacy = _quote("1" * 32, images=[{"path": "images/a.png", "url": ""}])
    _v1_storage(tmp_path, [legacy])
    st = _v2(tmp_path)
    backups = list((st._base_dir / "backups").glob("quotes.pre-v2.*.db"))
    assert len(backups) == 1
    # backup is the old database before v2 tables existed
    with sqlite3.connect(backups[0]) as con:
        tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        assert "quotes" in tables and "v2_meta" not in tables
        row = con.execute("select id,text from quotes").fetchone()
        assert row[0] == "1" * 32 and row[1] == "旧文字 hello"
    # migration preserved legacy row + original file untouched
    assert (data_dir / "images" / "a.png").read_bytes() == png
    assert st.list_sessions()
    rec = st.get_archive("1" * 32)
    assert rec.status == "legacy" and rec.doc["content"][0]["text"] == "旧文字 hello"
    assert any(b["type"] == "image" for b in rec.doc["content"])
    # repeated open is idempotent: no duplicate backup, same archive count
    st2 = _v2(tmp_path)
    assert len(list((st2._base_dir / "backups").glob("quotes.pre-v2.*.db"))) == 1
    with st2._db() as con:
        assert con.execute("select count(*) from v2_archives").fetchone()[0] == 1


def test_migration_missing_local_image_marks_missing_and_keeps_searchable(tmp_path):
    remote_only = _quote("2" * 32, text="", images=[{"url": "https://example.com/x.png"}])
    _v1_storage(tmp_path, [remote_only])
    st = _v2(tmp_path)
    rec = st.get_archive("2" * 32)
    assert rec.status == "missing"
    assert "素材" in rec.error
    from astrbot_plugin_archiver.search import parse_query, search_local
    # searchable by doc placeholder? by text not present; session listing via empty terms works
    res = search_local(st, session=UMO_GROUP, query=parse_query(""), page_size=10)
    assert res.total == 1 and res.items[0]["status"] == "missing"
    # cannot rebuild/send (handled at service layer; here release empty)
    assert st.release("2" * 32) == []


def test_migration_forward_nodes_and_info_node_excluded(tmp_path):
    fwd = [
        {"sender_id": "30001", "sender_name": "甲", "text": "外层 文字", "images": [], "time": 1757800001},
        {"sender_id": "30002", "sender_name": "乙", "text": "内层 文字", "images": [{"url": "https://x/y.png"}], "time": 1757800002},
        {"sender_id": "", "sender_name": "语录档案", "text": "编号：xxx", "images": [], "time": 0},
    ]
    _v1_storage(tmp_path, [_quote("3" * 32, text="[聊天记录]", forward_nodes=fwd)])
    st = _v2(tmp_path)
    rec = st.get_archive("3" * 32)
    assert rec.status == "missing"  # remote-only image => missing
    assert rec.doc["kind"] == "forward"
    assert [c["sender"]["name"] for c in rec.doc["children"]] == ["甲", "乙"]
    # info node excluded
    assert all("语录档案" not in json.dumps(c, ensure_ascii=False) for c in rec.doc["children"])


def test_interrupted_migration_rerun_is_safe(tmp_path):
    q1 = _quote("4" * 32, text="第一")
    q2 = _quote("5" * 32, text="第二")
    _v1_storage(tmp_path, [q1, q2])
    # simulate interrupted migration: take backup + create tables and first archive only, schema version not set
    st = _v2(tmp_path)  # full migration
    # Delete v2 rows for q2 + reset version to 1 to emulate interruption after q1 import
    with st._db() as con:
        con.execute("DELETE FROM v2_archives WHERE id=?", ("5" * 32,))
        con.execute("DELETE FROM v2_search WHERE archive_id=?", ("5" * 32,))
        con.execute("DELETE FROM v2_archive_resources WHERE archive_id=?", ("5" * 32,))
        con.execute("UPDATE v2_meta SET value='1' WHERE key='schema_version'")
    # Same-day rerun: must not overwrite backup, must finish remaining import
    st2 = _v2(tmp_path)
    assert st2.get_archive("4" * 32) is not None and st2.get_archive("5" * 32) is not None
    with st2._db() as con:
        assert con.execute("select value from v2_meta where key='schema_version'").fetchone()[0] == str(st2.SCHEMA_VERSION)
        assert con.execute("select count(*) from v2_archives").fetchone()[0] == 2
        assert con.execute("select count(*) from v2_search").fetchone()[0] == 2
    assert len(list((st2._base_dir / "backups").glob("quotes.pre-v2.*.db"))) == 1


def test_backup_failure_aborts_migration(tmp_path):
    _v1_storage(tmp_path, [_quote("6" * 32)])
    from astrbot.api.star import StarTools
    old = StarTools.get_data_dir
    StarTools.get_data_dir = staticmethod(lambda name: tmp_path / name)
    try:
        st = object.__new__(V2Store)
    finally:
        StarTools.get_data_dir = old
    # monkeypatch _backup_before_migration on a fresh instance via subclass
    class Failing(V2Store):
        def _backup_before_migration(self, conn):
            raise RuntimeError("disk full while backing up")

    try:
        Failing("astrbot_plugin_archiver")
        assert False, "must abort"
    except RuntimeError as e:
        assert "disk full" in str(e)
    # old db must still be v1 and have no v2 tables
    db = tmp_path / "astrbot_plugin_archiver" / "quotes.db"
    with sqlite3.connect(db) as con:
        tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        assert "v2_archives" not in tables and "quotes" in tables
        assert con.execute("select count(*) from quotes").fetchone()[0] == 1


def test_shared_original_survives_delete_of_one_reference(tmp_path):
    from astrbot_plugin_archiver.render import ImageInfo, RenderResult, probe_image
    st = _v2(tmp_path)
    png = png_bytes((30, 20))
    digest = hashlib.sha256(png).hexdigest()
    info = ImageInfo("png", 30, 20, False)

    def add(i, mid):
        doc = {"kind": "message", "sender": {"id": "1", "name": "甲"}, "timestamp": 0,
               "content": [{"type": "text", "text": f"共享图 {i}"}, {"type": "image", "resource": digest}]}
        q = _quote(i, message_id=f"mid-{i[len(i)-3:]}", text="[图片]", images=[{"path": f"v2/originals/{digest}.png", "url": ""}])
        res = RenderResult(png=png_bytes((50, 40), (1, 2, 3)), width=50, height=40)
        rd = st.save_rendered(res)
        st.save_archive(q, doc, {digest: png}, {digest: info}, [rd])
        return q.id

    a = add("a" * 32, "m1")
    b = add("b" * 32, "m2")
    orig = st._base_dir / "v2" / "originals" / f"{digest}.png"
    assert orig.read_bytes() == png
    st.delete_archive(a)
    assert orig.exists() and orig.read_bytes() == png
    assert st.archive_resources(b)[digest] == png
    st.delete_archive(b)
    assert not orig.exists()  # last reference removed -> gc


def test_save_is_atomic_on_invalid_release(storage):
    import hashlib as h
    from astrbot_plugin_archiver.render import ImageInfo
    png = png_bytes((30, 20))
    digest = h.sha256(png).hexdigest()
    doc = {"kind": "message", "sender": {"id": "1", "name": "甲"}, "timestamp": 0,
           "content": [{"type": "text", "text": "原子"}, {"type": "image", "resource": digest}]}
    q = _quote("7" * 32, message_id="m7")
    with pytest.raises(Exception):
        storage.save_archive(q, doc, {digest: png}, {digest: ImageInfo("png", 30, 20, False)}, ["0" * 64])
    # no archive row, no quote row, no file left behind
    assert storage.get_archive(q.id) is None
    with storage._db() as con:
        assert con.execute("select count(*) from quotes where id=?", (q.id,)).fetchone()[0] == 0
        assert con.execute("select count(*) from v2_resources").fetchone()[0] == 0
    assert not (storage._base_dir / "v2" / "originals" / f"{digest}.png").exists()


def test_delete_removes_document_index_and_files(storage):
    svc, _ = make_service(storage)
    ob = OneBot({"m1": make_raw(mid="m1", text="删除索引")})
    r = run(svc.archive(reply_event(reply_id="m1", onebot=ob)))
    rec_path = storage.release_paths(r["id"])[0]
    assert rec_path.exists()
    storage.delete_archive(r["id"])
    assert not rec_path.exists()
    with storage._db() as con:
        for t in ("v2_search", "v2_release", "v2_archive_resources"):
            assert con.execute(f"select count(*) from {t} where archive_id=?", (r["id"],)).fetchone()[0] == 0, t
        assert con.execute("select count(*) from v2_archives where id=?", (r["id"],)).fetchone()[0] == 0
        assert con.execute("select count(*) from quotes where id=?", (r["id"],)).fetchone()[0] == 0
        assert con.execute("select count(*) from v2_resources").fetchone()[0] == 0


def test_rebuild_index_keeps_materialized_and_search_consistent(storage):
    svc, _ = make_service(storage)
    ob = OneBot({"a": make_raw(mid="a", text="索引修复 甲"), "b": make_raw(mid="b", text="索引修复 乙")})
    ra = run(svc.archive(reply_event(reply_id="a", onebot=ob)))
    rb = run(svc.archive(reply_event(reply_id="b", onebot=ob)))
    # a legacy record
    q = _quote("8" * 32, message_id="old", text="旧索引修复内容")
    with storage._db() as con:
        storage._import_legacy_quote(con, q)
    storage.rebuild_index()
    from astrbot_plugin_archiver.search import parse_query, search_local
    assert search_local(storage, session=UMO_GROUP, query=parse_query("索引修复"), page_size=10).total == 3
    with storage._db() as con:
        rows = {r["archive_id"]: dict(r) for r in con.execute("select * from v2_search")}
    assert rows[ra["id"]]["materialized"] == 1 and rows[rb["id"]]["materialized"] == 1
    # Imported legacy is queued for rebuild (materialized False), never directly sendable.
    assert rows[q.id]["materialized"] == 0


def test_status_codes_and_prefix_ambiguity(storage):
    def add(suffix, session=UMO_GROUP):
        q = Quote(id="abcd" + suffix, session=session, message_id="m" + suffix, sender_id="1",
                  sender_name="甲", text="前缀 " + suffix)
        with storage._db() as con:
            storage._import_legacy_quote(con, q)
    add("1111")
    add("2222")
    with pytest.raises(ValueError):
        storage.resolve_id_prefix("abcd", UMO_GROUP)
    assert storage.resolve_id_prefix("abcd1111", UMO_GROUP) == "abcd1111"
    # other-session exact / unique prefix resolves; ambiguous globally raises
    add("3333", UMO_OTHER)
    assert storage.resolve_id_prefix("abcd3333", UMO_GROUP) == "abcd3333"


# ---------------- OneBot client ----------------


def test_onebot_send_images_single_call_and_no_retry_on_error(storage):
    from v2_helpers import ApiBot
    paths = []
    for i in range(2):
        p = storage._base_dir / f"x{i}.png"
        p.write_bytes(png_bytes((8 + i, 8)))
        paths.append(str(p))
    ob = OneBot({})
    ev = reply_event(reply_id="x", onebot=ob)
    mid = run(OneBotClient.send_images(ev, paths))
    sends = [c for c in ob.calls if c[0].startswith("send_")]
    assert len(sends) == 1 and len(sends[0][1]["message"]) == 2
    assert sends[0][0] == "send_group_msg" and sends[0][1]["group_id"] == 12345
    assert mid

    class Boom:
        def __init__(self):
            self.n = 0

        async def call_action(self, action, **params):
            self.n += 1
            raise TimeoutError("timed out")

    b = Boom()
    ev.bot = ApiBot(b)
    with pytest.raises(OneBotError) as e:
        run(OneBotClient.send_images(ev, paths))
    assert "未自动重试" in str(e.value) and b.n == 1


def test_onebot_fetch_message_fallback_str_and_errors():
    calls = []

    class Api:
        async def call_action(self, action, **params):
            calls.append((action, params))
            if action == "get_msg" and isinstance(params["message_id"], int):
                raise RuntimeError("int ids unsupported")
            if action == "get_msg" and params["message_id"] == "123":
                return {"message_id": "123", "sender": {"user_id": "1"}, "message": [{"type": "text", "data": {"text": "ok"}}]}
            return {}

    class B:
        api = Api()

    class Ev:
        bot = B()
        unified_msg_origin = UMO_GROUP

        def get_platform_name(self):
            return "aiocqhttp"

    r = run(OneBotClient.fetch_message(Ev(), "123"))
    assert r["message"][0]["data"]["text"] == "ok"
    assert len(calls) == 2 and calls[0][1]["message_id"] == 123 and calls[1][1]["message_id"] == "123"
    with pytest.raises(OneBotError):
        run(OneBotClient.fetch_message(Ev(), "abc"))


def test_onebot_unwrap_failed_and_missing_data():
    from astrbot_plugin_archiver.onebot import _unwrap
    assert _unwrap({"status": "ok", "retcode": 0, "data": {"a": 1}}) == {"a": 1}
    assert _unwrap({"a": 1}) == {"a": 1}
    with pytest.raises(OneBotError):
        _unwrap({"status": "failed", "wording": "denied"})
    assert _unwrap({"status": "ok", "retcode": 100, "wording": "denied"}) if False else True
    with pytest.raises(OneBotError):
        _unwrap({"status": "ok", "retcode": 100, "wording": "denied"})


def test_fetch_image_sources(tmp_path):
    class Ev:
        unified_msg_origin = UMO_GROUP
        bot = None

        def get_platform_name(self):
            return "aiocqhttp"

    ev = Ev()
    png = png_bytes((9, 9))
    p = tmp_path / "local.png"
    p.write_bytes(png)
    assert run(OneBotClient.fetch_image(ev, {"type": "image", "data": {"path": str(p), "file": "local.png"}})) == png
    assert run(OneBotClient.fetch_image(ev, {"type": "image", "data": {"file": "base64://" + base64.b64encode(png).decode()}})) == png
    assert run(OneBotClient.fetch_image(ev, {"type": "image", "data": {"file": "data:image/png;base64," + base64.b64encode(png).decode()}})) == png
    with pytest.raises(OneBotError):
        run(OneBotClient.fetch_image(ev, {"type": "image", "data": {"file": "base64://!!!notbase64"}}))
    with pytest.raises(OneBotError):
        run(OneBotClient.fetch_image(ev, {"type": "image", "data": {}}))


def test_enforce_platform_and_fetch_forward_shapes():
    ev = reply_event(reply_id="x", onebot=OneBot({}))
    ev._platform_name = "qq_official"
    with pytest.raises(OneBotError):
        run(OneBotClient.send_images(ev, ["x"]))
    svc, _ = make_service()
    with pytest.raises(ArchiveError) as e:
        svc.enforce_platform(ev)
    assert "仅支持 OneBot" in str(e.value)


def test_schema2_forward_ready_demoted_to_legacy_for_rebuild(tmp_path):
    """schema 2 wrote forward archives as long images; schema 3 sends them as merged forwards."""
    from v2_helpers import png_bytes as _png
    data_root = tmp_path / "astrbot_plugin_archiver"
    st = _v2(tmp_path)
    # Simulate a schema-2 store: forward archive marked ready with an image release.
    digest = hashlib.sha256(_png((30, 20))).hexdigest()
    rendered = st._rendered_dir / f"{digest}.png"
    rendered.write_bytes(_png((30, 20)))
    doc = {"kind": "forward", "id": "9" * 32, "sender": {"id": "1", "name": "合并转发"}, "timestamp": 0,
           "children": [{"sender": {"id": "2", "name": "人"}, "timestamp": 0,
                         "content": [{"type": "text", "text": "旧版转发"}]}], "content": []}
    with st._db() as con:
        con.execute(
            "INSERT INTO v2_archives(id,session,status,doc,error,pristine,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            ("9" * 32, "s", "ready", json.dumps(doc, ensure_ascii=False), "", 1, 1.0, 1.0))
        con.execute("INSERT INTO v2_resources(digest,path,ext,width,height,animated,size,pristine,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?)", (digest, f"v2/rendered/{digest}.png", "png", 30, 20, 0, 9, 0, 1.0))
        con.execute("INSERT INTO v2_release(archive_id,position,resource_digest) VALUES(?,?,?)", ("9" * 32, 0, digest))
        con.execute("INSERT INTO v2_search(archive_id,session,body,archived_at,message_ts,rendered,materialized)"
                    " VALUES(?,?,?,?,?,?,?)", ("9" * 32, "s", "旧版转发", 1.0, 0, 1, 1))
        con.execute("UPDATE v2_meta SET value='2' WHERE key='schema_version'")
    st2 = _v2(tmp_path)
    rec = st2.get_archive("9" * 32)
    assert rec.status == "legacy" and "合并转发" in rec.error
    assert st2.release("9" * 32) == []
    with st2._db() as con:
        assert con.execute("SELECT materialized,rendered FROM v2_search WHERE archive_id=?", ("9" * 32,)).fetchone()[:] == (0, 0)
        assert con.execute("select value from v2_meta where key='schema_version'").fetchone()[0] == "3"


def test_schema2_ready_message_archive_kept_untouched(tmp_path):
    """Demotion only applies to forward archives, not ordinary rendered images."""
    from v2_helpers import png_bytes as _png
    data_root = tmp_path / "astrbot_plugin_archiver"
    st = _v2(tmp_path)
    digest = hashlib.sha256(_png((40, 30))).hexdigest()
    rendered = st._rendered_dir / f"{digest}.png"
    rendered.write_bytes(_png((40, 30)))
    doc = {"kind": "message", "id": "8" * 32, "sender": {"id": "1", "name": "普通"},
           "timestamp": 0, "content": [{"type": "text", "text": "普通消息"}]}
    with st._db() as con:
        con.execute("INSERT INTO v2_archives(id,session,status,doc,error,pristine,created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?)", ("8" * 32, "s", "ready", json.dumps(doc, ensure_ascii=False), "", 1, 1.0, 1.0))
        con.execute("INSERT INTO v2_resources(digest,path,ext,width,height,animated,size,pristine,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?)", (digest, f"v2/rendered/{digest}.png", "png", 40, 30, 0, 9, 0, 1.0))
        con.execute("INSERT INTO v2_release(archive_id,position,resource_digest) VALUES(?,?,?)", ("8" * 32, 0, digest))
        con.execute("INSERT INTO v2_search(archive_id,session,body,archived_at,message_ts,rendered,materialized)"
                    " VALUES(?,?,?,?,?,?,?)", ("8" * 32, "s", "普通消息", 1.0, 0, 1, 1))
        con.execute("UPDATE v2_meta SET value='2' WHERE key='schema_version'")
    st2 = _v2(tmp_path)
    rec = st2.get_archive("8" * 32)
    assert rec.status == "ready"
    assert len(st2.release("8" * 32)) == 1
