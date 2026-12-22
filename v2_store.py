"""v2 存档存储：文档、无损原件、固化的发送图片、检索索引与可重复迁移。

在 v1 的 SQLite 表和目录旁边新增 ``v2_*`` 表与 ``v2/`` 目录，不改写旧表里的
数据，也不删除 v1 文件。渲染后的 PNG 与发送清单在保存时一起固化成事实；之后
调用只读这份清单，不会再渲染或访问远端地址。
"""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from astrbot.api import logger

from .models import Quote
from .render import ImageInfo, RenderResult
from .storage import QuoteStorage

_INFO_NODES = {"语录档案", "保存成功"}
_TEXT_ONLY_PLACEHOLDERS = {"[图片]", "[语音]", "[视频]", "[文件]", "[表情]", "[转发消息]"}


@dataclass(frozen=True)
class ArchiveRecord:
    id: str
    session: str
    status: str  # ready | legacy | missing
    doc: dict[str, Any]
    error: str
    created_at: float
    updated_at: float
    pristine: bool


@dataclass(frozen=True)
class SearchHit:
    archive_id: str
    session: str
    body: str
    people_names: list[str]
    people_ids: list[str]
    archived_at: float
    message_ts: int
    has_image: bool
    materialized: bool
    status: str
    error: str
    doc: dict[str, Any]


class V2Store(QuoteStorage):
    """v2 持久化层。只允许 ``save_archive`` 新建 ready 存档。"""

    SCHEMA_VERSION = 3

    def __init__(self, plugin_name: str):
        super().__init__(plugin_name)
        self._originals_dir = self._base_dir / "v2" / "originals"
        self._rendered_dir = self._base_dir / "v2" / "rendered"
        self._backups_dir = self._base_dir / "backups"
        for directory in (self._originals_dir, self._rendered_dir, self._backups_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self._fts = False
        self._init_v2()

    # ---------- schema / migration ----------

    def _init_v2(self) -> None:
        with self._db() as conn:
            # Must back up BEFORE any schema change: executescript commits, so
            # taking the backup afterwards would save an already-altered v1 file.
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_meta'"
            ).fetchone()
            current = 0
            if exists:
                row = conn.execute(
                    "SELECT value FROM v2_meta WHERE key='schema_version'"
                ).fetchone()
                current = int(row["value"]) if row else 0
            if current < self.SCHEMA_VERSION:
                self._backup_before_migration(conn)
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS v2_meta (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS v2_archives (
                    id TEXT PRIMARY KEY,
                    session TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'legacy',
                    doc TEXT NOT NULL DEFAULT '{}',
                    error TEXT NOT NULL DEFAULT '',
                    pristine INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_v2_archives_session
                    ON v2_archives(session);
                CREATE TABLE IF NOT EXISTS v2_resources (
                    digest TEXT PRIMARY KEY,
                    path TEXT NOT NULL,
                    ext TEXT NOT NULL DEFAULT '',
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    animated INTEGER NOT NULL DEFAULT 0,
                    size INTEGER NOT NULL DEFAULT 0,
                    pristine INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS v2_release (
                    archive_id TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    resource_digest TEXT NOT NULL,
                    PRIMARY KEY (archive_id, position)
                );
                CREATE TABLE IF NOT EXISTS v2_archive_resources (
                    archive_id TEXT NOT NULL,
                    resource_digest TEXT NOT NULL,
                    PRIMARY KEY (archive_id, resource_digest)
                );
                CREATE TABLE IF NOT EXISTS v2_search (
                    archive_id TEXT PRIMARY KEY,
                    session TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    people_text TEXT NOT NULL DEFAULT '',
                    people_ids TEXT NOT NULL DEFAULT '',
                    archived_at REAL NOT NULL DEFAULT 0,
                    message_ts INTEGER NOT NULL DEFAULT 0,
                    has_image INTEGER NOT NULL DEFAULT 0,
                    rendered INTEGER NOT NULL DEFAULT 0,
                    materialized INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_v2_search_session_ts
                    ON v2_search(session, message_ts DESC, archived_at DESC);
                CREATE TABLE IF NOT EXISTS v2_forward_release (
                    archive_id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    created_at REAL NOT NULL DEFAULT 0
                );
                """
            )
            self._fts = self._ensure_fts(conn)
            row = conn.execute(
                "SELECT value FROM v2_meta WHERE key='schema_version'"
            ).fetchone()
            current = int(row["value"]) if row else 0
            if current < self.SCHEMA_VERSION:
                rows = conn.execute("SELECT * FROM quotes ORDER BY rowid").fetchall()
                for row in rows:
                    # 新保存时同一事务写入 v2_archives，所以上次迁移中断后重跑
                    # 不会再次导入已完成的记录。
                    quote = self._row_to_quote(row)
                    if conn.execute(
                        "SELECT 1 FROM v2_archives WHERE id=?", (quote.id,)
                    ).fetchone():
                        # 已迁移但旧兼容行曾被清空：补回供旧面板/删除查找依赖的行。
                        self._ensure_legacy_row(conn, quote)
                        continue
                    self._import_legacy_quote(conn, quote)
                if current == 2:
                    self._demote_image_forward_archives(conn)
                conn.execute(
                    "INSERT OR REPLACE INTO v2_meta(key,value) VALUES('schema_version',?)",
                    (str(self.SCHEMA_VERSION),),
                )

    def _demote_image_forward_archives(self, conn: sqlite3.Connection) -> None:
        """schema 2 的转发存档曾把长图作为发送产物；改回合并转发后需管理员重建。

        普通消息（原图直发或图文长图）不受影响。只降级确实由本存储写出的
        forward 文档，且保留文档、原件和检索索引，重建时无需重新抓取。
        """
        rows = conn.execute(
            "SELECT id,session,doc FROM v2_archives WHERE status='ready'"
        ).fetchall()
        for row in rows:
            try:
                doc = json.loads(row["doc"] or "{}")
            except (TypeError, ValueError):
                continue
            if str(doc.get("kind") or "message") != "forward":
                continue
            conn.execute("DELETE FROM v2_release WHERE archive_id=?", (row["id"],))
            conn.execute(
                "UPDATE v2_archives SET status='legacy', error=?, updated_at=? WHERE id=?",
                ("旧版转发存档发送的是长图，已停用；请在管理页重建为合并转发。",
                 time.time(), row["id"]),
            )
            conn.execute(
                "UPDATE v2_search SET materialized=0, rendered=0 WHERE archive_id=?",
                (row["id"],),
            )

    @staticmethod
    def _ensure_fts(conn: sqlite3.Connection) -> bool:
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS v2_fts USING fts5("
                "body, tokenize='trigram')"
            )
            return True
        except sqlite3.OperationalError:
            return False

    def _backup_before_migration(self, conn: sqlite3.Connection) -> None:
        """用 SQLite 备份接口保存旧库；同一天只留一份，备份失败中止迁移。"""
        stamp = time.strftime("%Y%m%d")
        target = self._backups_dir / f"quotes.pre-v2.{stamp}.db"
        if target.exists():
            return
        try:
            conn.commit()
            dest = sqlite3.connect(target)
            try:
                conn.backup(dest)
            finally:
                dest.close()
        except Exception as exc:  # noqa: BLE001
            target.unlink(missing_ok=True)
            raise RuntimeError(f"v1 数据库迁移前备份失败，已停止迁移：{exc}") from exc
        logger.info(f"[archiver] v2 migration backup: {target}")

    # ---------- 路径 / 资源 ----------

    def _resolve_rel(self, rel: str) -> Path | None:
        if not rel:
            return None
        try:
            full = (self._base_dir / rel).resolve()
            full.relative_to(self._base_dir.resolve())
        except (OSError, ValueError):
            return None
        return full if full.is_file() else None

    def resource_path(self, digest: str) -> Path | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT path FROM v2_resources WHERE digest=?", (digest,)
            ).fetchone()
        return self._resolve_rel(str(row["path"])) if row else None

    @staticmethod
    def _write_once(data: bytes, path: Path) -> None:
        if path.exists():
            return
        tmp = path.with_name(path.name + f".{time.time_ns()}.tmp")
        tmp.write_bytes(data)
        tmp.replace(path)

    def _store_rendered_file(self, result: RenderResult) -> str:
        """把新渲染 PNG 写入内容寻址文件，但不写库（由归档事务决定是否登记）。"""
        digest = hashlib.sha256(result.png).hexdigest()
        path = self._rendered_dir / f"{digest}.png"
        self._write_once(result.png, path)
        return digest

    def save_rendered(self, result: RenderResult) -> str:
        return self._store_rendered_file(result)

    def discard_unreferenced(self, digest: str) -> None:
        """归档事务失败后清理本次新建、未被任何记录引用的派生文件。"""
        with self._db() as conn:
            used = (
                conn.execute("SELECT 1 FROM v2_release WHERE resource_digest=? LIMIT 1", (digest,)).fetchone()
                or conn.execute("SELECT 1 FROM v2_archive_resources WHERE resource_digest=? LIMIT 1", (digest,)).fetchone()
                or conn.execute("SELECT 1 FROM v2_resources WHERE digest=? AND path NOT LIKE 'v2/rendered/%'", (digest,)).fetchone()
            )
        if used is None:
            (self._rendered_dir / f"{digest}.png").unlink(missing_ok=True)

    def _register_release_resource(
        self, conn: sqlite3.Connection, digest: str, *, rendered: bool = True
    ) -> None:
        """事务内登记已写入的发送产物（原图必须已由 images 分支登记）。"""
        if conn.execute(
            "SELECT 1 FROM v2_resources WHERE digest=?", (digest,)
        ).fetchone():
            return
        if not rendered:
            raise RuntimeError("发送清单引用了未登记的图片资源")
        path = self._rendered_dir / f"{digest}.png"
        if not path.is_file():
            raise RuntimeError("发送清单引用的渲染图片不存在")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise RuntimeError("渲染图片写入后校验失败")
        from .render import probe_image

        info = probe_image(data)
        conn.execute(
            "INSERT INTO v2_resources"
            "(digest,path,ext,width,height,animated,size,pristine,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (
                digest, f"v2/rendered/{digest}.png", "png", info.width,
                info.height, 0, len(data), 0, time.time(),
            ),
        )

    def resource_bytes(self, digest: str) -> bytes:
        path = self.resource_path(digest)
        if path is None:
            raise FileNotFoundError("原始素材文件缺失")
        return path.read_bytes()

    def archive_resources(self, archive_id: str) -> dict[str, bytes]:
        """读取文档引用的全部原图字节用于重建/重新渲染。"""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT r.digest,r.path FROM v2_archive_resources a"
                " JOIN v2_resources r ON r.digest=a.resource_digest"
                " WHERE a.archive_id=?",
                (archive_id,),
            ).fetchall()
        out: dict[str, bytes] = {}
        for row in rows:
            path = self._resolve_rel(str(row["path"]))
            if path is None:
                raise FileNotFoundError("存档原始素材缺失")
            out[str(row["digest"])] = path.read_bytes()
        return out

    def _register_legacy_resource(
        self, conn: sqlite3.Connection, rel: str, data: bytes
    ) -> str | None:
        """登记旧 images/ 文件，不改写字节；无法识别的文件不冒充原图。"""
        from .render import probe_image

        try:
            info = probe_image(data)
        except Exception:
            return None
        digest = hashlib.sha256(data).hexdigest()
        row = conn.execute(
            "SELECT path FROM v2_resources WHERE digest=?", (digest,)
        ).fetchone()
        if row is not None and self._resolve_rel(str(row["path"])) is not None:
            return digest
        # 旧图此前可能已被 v1 压缩，仍按旧资源保存，绝不能标记为无损原件。
        conn.execute(
            "INSERT OR REPLACE INTO v2_resources"
            "(digest,path,ext,width,height,animated,size,pristine,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (
                digest, rel, info.ext, info.width, info.height, int(info.animated),
                len(data), 0, time.time(),
            ),
        )
        return digest

    # ---------- v1 数据转为可浏览文档 ----------

    @staticmethod
    def _all_blocks(doc: dict):
        def walk(blocks):
            for b in blocks or []:
                if isinstance(b, dict):
                    yield b
                    if b.get("type") == "forward":
                        for c in b.get("children") or []:
                            if isinstance(c, dict):
                                yield from walk(c.get("content") or [])
        yield from walk(doc.get("content") or [])
        for c in doc.get("children") or []:
            if isinstance(c, dict):
                yield from walk(c.get("content") or [])

    def _ensure_legacy_row(self, conn: sqlite3.Connection, q: Quote) -> None:
        """v2 行已存在时不改写它；仅保证旧兼容行存在。"""
        conn.execute(
            "INSERT OR IGNORE INTO quotes"
            "(id,session,message_id,sender_id,sender_name,text,images,forward_nodes,"
            "archived_by,archived_by_name,archived_at_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            self._quote_params(q),
        )

    def _import_legacy_quote(self, conn: sqlite3.Connection, q: Quote) -> None:
        used: set[str] = set()
        missing = False

        def add_images(items: Iterable[dict], blocks: list[dict]) -> None:
            nonlocal missing
            for item in items:
                if not isinstance(item, dict):
                    continue
                rel = str(item.get("path") or "").strip()
                path = self._resolve_rel(rel) if rel else None
                if path is None:
                    if item.get("url") or item.get("file"):
                        blocks.append({"type": "placeholder", "label": "[图片素材缺失，仅有远程引用]"})
                    else:
                        blocks.append({"type": "placeholder", "label": "[图片素材缺失]"})
                    missing = True
                    continue
                try:
                    data = path.read_bytes()
                except OSError:
                    blocks.append({"type": "placeholder", "label": "[图片素材无法读取]"})
                    missing = True
                    continue
                digest = self._register_legacy_resource(conn, rel, data)
                if digest is None:
                    blocks.append({"type": "placeholder", "label": "[图片素材无法解码]"})
                    missing = True
                    continue
                blocks.append({"type": "image", "resource": digest})
                used.add(digest)

        nodes = [
            n for n in q.forward_nodes
            if isinstance(n, dict) and str(n.get("sender_name") or "") not in _INFO_NODES
        ]
        if nodes:
            doc: dict[str, Any] = {
                "kind": "forward",
                "sender": {"id": q.sender_id, "name": "合并转发"},
                "timestamp": 0,
                "children": [],
                "content": [],
            }
            for node in nodes:
                text = str(node.get("text") or "").strip()
                blocks: list[dict] = [{"type": "text", "text": text}] if text else []
                add_images(node.get("images") or [], blocks)
                if not blocks:
                    blocks.append({"type": "placeholder", "label": "[无内容]"})
                doc["children"].append(
                    {
                        "sender": {
                            "name": str(node.get("sender_name") or "未知用户"),
                            "id": str(node.get("sender_id") or ""),
                        },
                        "timestamp": int(float(node.get("time") or 0) or 0),
                        "content": blocks,
                    }
                )
        else:
            text = str(q.text or "")
            if text.strip() in _TEXT_ONLY_PLACEHOLDERS:
                text = ""  # v1 仅记录了占位符，不能冒充原始文字
            blocks = [{"type": "text", "text": text.strip()}] if text.strip() else []
            add_images(q.images or [], blocks)
            if not blocks:
                blocks.append({"type": "placeholder", "label": "[旧存档缺少内容]"})
                missing = missing or not (q.images or [])
            doc = {
                "kind": "message",
                "sender": {"id": q.sender_id, "name": q.sender_name or "未知用户"},
                "timestamp": 0,
                "content": blocks,
            }
        doc["id"] = q.id
        # 旧表与 v2 表始终同时有这一行，供旧面板、删除映射与收录人筛选使用。
        conn.execute("INSERT OR IGNORE INTO quotes"
                     " (id,session,message_id,sender_id,sender_name,text,images,forward_nodes,"
                     " archived_by,archived_by_name,archived_at_ts)"
                     " VALUES(?,?,?,?,?,?,?,?,?,?,?)", self._quote_params(q))
        conn.execute(
            "INSERT OR IGNORE INTO v2_archives"
            "(id,session,status,doc,error,pristine,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (
                q.id, q.session, "missing" if missing else "legacy", json.dumps(doc, ensure_ascii=False),
                "部分图片素材缺失；可以搜索，但不能生成存档图" if missing else
                "旧存档尚待生成发送图片，可在管理页逐条重建" if not missing else "",
                0, q.archived_at_ts or time.time(), time.time(),
            ),
        )
        for digest in used:
            conn.execute(
                "INSERT OR IGNORE INTO v2_archive_resources(archive_id,resource_digest)"
                " VALUES(?,?)", (q.id, digest),
            )
        # Imported / migrated v1 entries are browsable but never sendable until
        # an explicit rebuild materializes a release list.
        self._index_doc(conn, q.id, q.session, doc, q.archived_at_ts or 0.0, materialized=False, rendered=False)

    # ---------- 记录读取 ----------

    @staticmethod
    def _record(row: Any) -> ArchiveRecord:
        data = dict(row)
        try:
            doc = json.loads(data.get("doc") or "{}")
        except (TypeError, ValueError):
            doc = {}
        return ArchiveRecord(
            id=str(data.get("id") or ""), session=str(data.get("session") or ""),
            status=str(data.get("status") or "legacy"),
            doc=doc if isinstance(doc, dict) else {},
            error=str(data.get("error") or ""),
            created_at=float(data.get("created_at") or 0),
            updated_at=float(data.get("updated_at") or 0),
            pristine=bool(data.get("pristine")),
        )

    def owner_of(self, archive_id: str) -> dict[str, str]:
        """归属字段来自旧 Quote 的 sender_*，保留显式 @人/转发默认归属语义。"""
        with self._db() as conn:
            row = conn.execute(
                "SELECT sender_id,sender_name FROM quotes WHERE id=?", (archive_id,)
            ).fetchone()
        if row is None:
            return {"id": "", "name": ""}
        return {
            "id": str(row["sender_id"] or ""), "name": str(row["sender_name"] or ""),
        }

    def get_archive(self, archive_id: str) -> ArchiveRecord | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM v2_archives WHERE id=?", (archive_id,)
            ).fetchone()
        return self._record(row) if row is not None else None

    def find_archive_by_message(
        self, session: str, message_id: str
    ) -> ArchiveRecord | None:
        if not message_id:
            return None
        with self._db() as conn:
            row = conn.execute(
                "SELECT a.* FROM v2_archives a JOIN quotes q ON q.id=a.id"
                " WHERE q.session=? AND q.message_id=? LIMIT 1",
                (session, message_id),
            ).fetchone()
        return self._record(row) if row is not None else None

    def resolve_id_prefix(self, prefix: str, session: str | None = None) -> str | None:
        """按编号前缀解析；有歧义时抛 ValueError，不取第一条。"""
        prefix = str(prefix or "").strip().lower()
        if not prefix:
            return None
        if session:
            exact = self.get_archive(prefix)
            if exact is not None and exact.session == session:
                return exact.id
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id,session FROM v2_archives WHERE lower(id) LIKE ? LIMIT 3",
                (prefix + "%",),
            ).fetchall()
        ids = {str(r["id"]) for r in rows}
        if not ids:
            return None
        if len(ids) > 1:
            # 如果完整编号恰好匹配其中一个，则视为精确无歧义。
            exact = [r for r in rows if str(r["id"]).lower() == prefix]
            if exact:
                return str(exact[0]["id"])
            raise ValueError("编号前缀不唯一，请多输入几位")
        return str(rows[0]["id"])

    # ---------- 写入 / 更新 ----------

    def save_archive(
        self,
        quote: Quote,
        doc: dict[str, Any],
        images: dict[str, bytes],
        infos: dict[str, ImageInfo],
        release: list[str],
        forward_payload: dict[str, Any] | None = None,
    ) -> None:
        """原子落库新存档。

        ``release`` 指向已经写好的原图或单张渲染 PNG。合并转发存档不发送
        图片清单，改为 ``forward_payload``（冻结的转发快照）；二者互斥。
        """
        is_forward = forward_payload is not None
        if is_forward and release:
            raise RuntimeError("合并转发存档不应同时写出图片清单")
        now = time.time()
        new_files: list[Path] = []
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for digest, data in images.items():
                    info = infos[digest]
                    path = self._originals_dir / f"{digest}.{info.ext}"
                    existed = path.exists()
                    self._write_once(data, path)
                    if not existed:
                        new_files.append(path)
                    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                        raise RuntimeError("无损原件写入后校验失败")
                    # 同一字节此前可能以旧图登记在 images/；用本体 v2 原件路径覆盖登记，
                    # 所有同摘要引用都指向同一份经 v2 校验的无损文件。
                    conn.execute(
                        "INSERT OR REPLACE INTO v2_resources"
                        "(digest,path,ext,width,height,animated,size,pristine,created_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            digest, f"v2/originals/{digest}.{info.ext}", info.ext,
                            info.width, info.height, int(info.animated), len(data),
                            1, now,
                        ),
                    )
                for pos, digest in enumerate(release):
                    self._register_release_resource(
                        conn, digest, rendered=digest not in images
                    )
                    conn.execute(
                        "INSERT INTO v2_release(archive_id,position,resource_digest)"
                        " VALUES(?,?,?)", (quote.id, pos, digest),
                    )
                conn.execute(
                    "INSERT OR REPLACE INTO quotes"
                    "(id,session,message_id,sender_id,sender_name,text,images,forward_nodes,"
                    "archived_by,archived_by_name,archived_at_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    self._quote_params(quote),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO v2_archives"
                    "(id,session,status,doc,error,pristine,created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (
                        quote.id, quote.session, "ready",
                        json.dumps(doc, ensure_ascii=False), "", 1, now, now,
                    ),
                )
                for digest in images:
                    conn.execute(
                        "INSERT OR IGNORE INTO v2_archive_resources"
                        "(archive_id,resource_digest) VALUES(?,?)",
                        (quote.id, digest),
                    )
                if is_forward:
                    from .forward import payload_images

                    for digest in payload_images(forward_payload):
                        if digest not in images:
                            raise RuntimeError("转发快照引用了未登记的图片资源")
                    conn.execute(
                        "INSERT OR REPLACE INTO v2_forward_release"
                        "(archive_id,payload,created_at) VALUES(?,?,?)",
                        (quote.id, json.dumps(forward_payload, ensure_ascii=False), now),
                    )
                self._index_doc(
                    conn, quote.id, quote.session, doc, quote.archived_at_ts,
                    materialized=True,
                )
                conn.commit()
            except Exception:
                conn.rollback()
                for path in new_files:
                    # 数据库中无引用才清理；共享的旧原图不在 new_files 中。
                    try:
                        with self._db() as check:
                            used = check.execute(
                                "SELECT 1 FROM v2_resources WHERE path=?", 
                                (f"v2/originals/{path.name}",),
                            ).fetchone()
                        if used is None:
                            path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise

    def mark_legacy_direct(self, archive_id: str, release: list[str]) -> bool:
        """旧存档本来就是纯图消息：直接用本机已登记的旧图，不排版成卡片。"""
        if not release:
            return False
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status FROM v2_archives WHERE id=?", (archive_id,)
                ).fetchone()
                if row is None or str(row["status"]) != "legacy":
                    conn.rollback()
                    return False
                for digest in release:
                    found = conn.execute(
                        "SELECT path FROM v2_resources WHERE digest=?", (digest,)
                    ).fetchone()
                    if found is None or self._resolve_rel(str(found["path"])) is None:
                        raise RuntimeError("旧原图文件缺失")
                conn.execute("DELETE FROM v2_release WHERE archive_id=?", (archive_id,))
                for pos, digest in enumerate(release):
                    conn.execute(
                        "INSERT INTO v2_release(archive_id,position,resource_digest)"
                        " VALUES(?,?,?)", (archive_id, pos, digest),
                    )
                conn.execute(
                    "UPDATE v2_archives SET status='ready', error='', updated_at=? WHERE id=?",
                    (time.time(), archive_id),
                )
                conn.execute(
                    "UPDATE v2_search SET materialized=1, rendered=0 WHERE archive_id=?",
                    (archive_id,),
                )
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise

    def mark_materialized(self, archive_id: str, result: RenderResult) -> bool:
        """为 legacy 存档生成并固化发送 PNG；已 ready 的存档不可重写。"""
        png_digest = self._store_rendered_file(result)
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status FROM v2_archives WHERE id=?", (archive_id,)
                ).fetchone()
                if row is None or str(row["status"]) != "legacy":
                    conn.rollback()
                    self.discard_unreferenced(png_digest)
                    return False
                self._register_release_resource(conn, png_digest, rendered=True)
                conn.execute("DELETE FROM v2_release WHERE archive_id=?", (archive_id,))
                conn.execute(
                    "INSERT INTO v2_release(archive_id,position,resource_digest)"
                    " VALUES(?,?,?)", (archive_id, 0, png_digest),
                )
                conn.execute(
                    "UPDATE v2_archives SET status='ready', error='', updated_at=? WHERE id=?",
                    (time.time(), archive_id),
                )
                conn.execute(
                    "UPDATE v2_search SET materialized=1, rendered=1 WHERE archive_id=?",
                    (archive_id,),
                )
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise

    def release(self, archive_id: str) -> list[tuple[int, str]]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT position,resource_digest FROM v2_release"
                " WHERE archive_id=? ORDER BY position", (archive_id,)
            ).fetchall()
        return [(int(r["position"]), str(r["resource_digest"])) for r in rows]

    def release_paths(self, archive_id: str) -> list[Path]:
        """发送唯一素材来源：已固化的图片清单 → 本机持久文件。"""
        out: list[Path] = []
        for _, digest in self.release(archive_id):
            path = self.resource_path(digest)
            if path is None:
                raise FileNotFoundError("存档图片缺失")
            out.append(path)
        return out

    def get_forward_release(self, archive_id: str) -> dict[str, Any] | None:
        """合并转发的冻结快照；不存在（普通消息或未重建的旧存档）返回 None。"""
        with self._db() as conn:
            row = conn.execute(
                "SELECT payload FROM v2_forward_release WHERE archive_id=?",
                (archive_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(str(row["payload"]))
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
            return None
        return payload

    def mark_forward_materialized(self, archive_id: str, payload: dict[str, Any]) -> bool:
        """为 legacy 转发存档固化本地转发快照并转为可发送（ready）。"""
        from .forward import payload_images

        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status,doc FROM v2_archives WHERE id=?", (archive_id,)
                ).fetchone()
                if row is None or str(row["status"]) != "legacy":
                    conn.rollback()
                    return False
                try:
                    doc = json.loads(row["doc"] or "{}")
                except (TypeError, ValueError):
                    doc = {}
                if str(doc.get("kind") or "message") != "forward":
                    conn.rollback()
                    return False
                # 快照引用的每张图都必须已登记为该存档资源且本地文件存在。
                for digest in payload_images(payload):
                    found = conn.execute(
                        "SELECT 1 FROM v2_archive_resources"
                        " WHERE archive_id=? AND resource_digest=?",
                        (archive_id, digest),
                    ).fetchone()
                    if found is None:
                        raise RuntimeError("转发快照引用了未登记的图片资源")
                    res = conn.execute(
                        "SELECT path FROM v2_resources WHERE digest=?", (digest,)
                    ).fetchone()
                    if res is None or self._resolve_rel(str(res["path"])) is None:
                        raise RuntimeError("转发图片原件缺失，无法重建")
                conn.execute("DELETE FROM v2_release WHERE archive_id=?", (archive_id,))
                conn.execute(
                    "INSERT OR REPLACE INTO v2_forward_release"
                    "(archive_id,payload,created_at) VALUES(?,?,?)",
                    (archive_id, json.dumps(payload, ensure_ascii=False), time.time()),
                )
                conn.execute(
                    "UPDATE v2_archives SET status='ready', error='', updated_at=? WHERE id=?",
                    (time.time(), archive_id),
                )
                conn.execute(
                    "UPDATE v2_search SET materialized=1, rendered=0 WHERE archive_id=?",
                    (archive_id,),
                )
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise

    # ---------- 删除 / 索引 ----------

    def _gc_resources(self, conn: sqlite3.Connection) -> None:
        alive = {str(r[0]) for r in conn.execute(
            "SELECT resource_digest FROM v2_archive_resources"
        )}
        alive |= {str(r[0]) for r in conn.execute("SELECT resource_digest FROM v2_release")}
        for row in conn.execute("SELECT digest,path,pristine FROM v2_resources").fetchall():
            digest = str(row["digest"])
            if digest in alive:
                continue
            if int(row["pristine"] or 0) or str(row["path"]).startswith("v2/"):
                path = self._resolve_rel(str(row["path"]))
                if path is not None:
                    try:
                        path.unlink()
                    except OSError:
                        # 文件被占用时保留资源行，下次删除再回收；不能删库里的引用。
                        continue
            conn.execute("DELETE FROM v2_resources WHERE digest=?", (digest,))

    def delete_archive(self, archive_id: str) -> bool:
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT session FROM v2_archives WHERE id=?", (archive_id,)
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return False
                old = conn.execute(
                    "SELECT rowid FROM v2_search WHERE archive_id=?", (archive_id,)
                ).fetchone()
                if old is not None and self._fts:
                    try:
                        conn.execute("DELETE FROM v2_fts WHERE rowid=?", (old["rowid"],))
                    except sqlite3.OperationalError:
                        pass
                conn.execute("DELETE FROM v2_release WHERE archive_id=?", (archive_id,))
                conn.execute("DELETE FROM v2_forward_release WHERE archive_id=?", (archive_id,))
                conn.execute("DELETE FROM v2_archive_resources WHERE archive_id=?", (archive_id,))
                conn.execute("DELETE FROM v2_search WHERE archive_id=?", (archive_id,))
                conn.execute("DELETE FROM sent_messages WHERE quote_id=?", (archive_id,))
                conn.execute(
                    "DELETE FROM quotes WHERE id=? AND session=?",
                    (archive_id, str(row["session"])),
                )
                conn.execute("DELETE FROM v2_archives WHERE id=?", (archive_id,))
                self._gc_resources(conn)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return True

    def rebuild_index(self) -> None:
        """仅用于升级后修复索引；所有内容都来自已经落库的 v2 文档。"""
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if self._fts:
                    conn.execute("DELETE FROM v2_fts")
                rows = conn.execute(
                    "SELECT id,session,doc,created_at FROM v2_archives"
                ).fetchall()
                for row in rows:
                    doc = json.loads(row["doc"] or "{}")
                    old = conn.execute(
                        "SELECT materialized, rendered FROM v2_search WHERE archive_id=?",
                        (row["id"],),
                    ).fetchone()
                    self._index_doc(
                        conn, str(row["id"]), str(row["session"]), doc,
                        float(row["created_at"] or 0),
                        materialized=bool(old["materialized"]) if old else False,
                        rendered=bool(old["rendered"]) if old else False,
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def _index_doc(
        self, conn: sqlite3.Connection, archive_id: str, session: str, doc: dict,
        archived_at: float, *, materialized: bool, rendered: bool | None = None,
    ) -> None:
        body_parts: list[str] = []
        names: list[str] = []
        ids: list[str] = []

        def person(p: Any) -> None:
            if not isinstance(p, dict):
                return
            name = str(p.get("name") or "").strip()
            pid = str(p.get("id") or "").strip()
            if name and name not in names:
                names.append(name)
            if pid and pid not in ids:
                ids.append(pid)

        def walk(blocks: Any) -> None:
            for block in blocks or []:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "text":
                    body_parts.append(str(block.get("text") or ""))
                elif kind == "mention":
                    body_parts.append("@" + str(block.get("name") or block.get("id") or ""))
                elif kind == "forward":
                    for child in block.get("children") or []:
                        if isinstance(child, dict):
                            person(child.get("sender"))
                            body_parts.append("\n")
                            walk(child.get("content") or [])
                            body_parts.append("\n")

        if str(doc.get("kind")) == "forward":
            for child in doc.get("children") or []:
                if not isinstance(child, dict):
                    continue
                person(child.get("sender"))
                walk(child.get("content") or [])
                body_parts.append("\n")
        else:
            person(doc.get("sender"))
            walk(doc.get("content") or [])

        def images_in(blocks: Any) -> bool:
            for block in blocks or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "image":
                    return True
                if block.get("type") == "forward" and any(
                    images_in(c.get("content") or []) for c in block.get("children") or []
                    if isinstance(c, dict)
                ):
                    return True
            return False

        has_image = images_in(doc.get("content")) or any(
            images_in(c.get("content") or []) for c in doc.get("children") or []
            if isinstance(c, dict)
        )
        body = "".join(body_parts)
        ts = int(doc.get("timestamp") or 0)
        if rendered is None:
            rendered = bool(has_image and not _is_direct_shape(doc) and materialized)
        old = conn.execute(
            "SELECT rowid FROM v2_search WHERE archive_id=?", (archive_id,)
        ).fetchone()
        if old is not None and self._fts:
            try:
                conn.execute("DELETE FROM v2_fts WHERE rowid=?", (old["rowid"],))
            except sqlite3.OperationalError:
                pass
        conn.execute(
            "INSERT OR REPLACE INTO v2_search"
            "(archive_id,session,body,people_text,people_ids,archived_at,message_ts,has_image,rendered,materialized)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                archive_id, session, body, "\n".join(names), "\n".join(ids),
                archived_at, ts, int(has_image),
                int(bool(rendered)), int(materialized),
            ),
        )
        if self._fts:
            try:
                rowid = conn.execute(
                    "SELECT rowid FROM v2_search WHERE archive_id=?", (archive_id,)
                ).fetchone()["rowid"]
                conn.execute(
                    "INSERT OR REPLACE INTO v2_fts(rowid,body) VALUES(?,?)", (rowid, body)
                )
            except sqlite3.OperationalError:
                pass

    def search_rows(
        self, session: str | None, *, terms: list[str], person_text: str,
        person_ids: list[str], start_ts: int | None, end_ts: int | None,
        has_image: bool | None, limit: int | None = None,
    ) -> list[SearchHit]:
        """按会话作用域取出候选；调用方随后做精确子串/短语校验。"""
        where: list[str] = []
        params: list[Any] = []
        if session:
            where.append("s.session = ?")
            params.append(session)
        if start_ts is not None:
            where.append("COALESCE(NULLIF(s.message_ts,0), CAST(s.archived_at AS INTEGER)) >= ?")
            params.append(start_ts)
        if end_ts is not None:
            where.append("COALESCE(NULLIF(s.message_ts,0), CAST(s.archived_at AS INTEGER)) <= ?")
            params.append(end_ts)
        if has_image is not None:
            where.append("s.has_image = ?")
            params.append(int(has_image))
        if person_ids:
            where.append("(" + " OR ".join(
                "(char(10)||s.people_ids||char(10)) LIKE ?" for _ in person_ids
            ) + ")")
            params += [f"%\n{pid}\n%" for pid in person_ids]
        elif person_text:
            where.append("s.people_text LIKE ?")
            params.append(f"%{person_text}%")
        use_fts = bool(
            self._fts and terms and len(terms) >= 2 and len(terms) <= 8
            and all(len(t) >= 3 for t in terms)
            and all('"' not in t and "*" not in t for t in terms)
        )
        if use_fts:
            match = " AND ".join('"' + t.replace('"', '""') + '"' for t in terms)
            sub_sql = (
                "s.archive_id IN (SELECT s2.archive_id FROM v2_search s2"
                " WHERE s2.rowid IN (SELECT rowid FROM v2_fts WHERE v2_fts MATCH ?)"
                + (" AND s2.session=?" if session else "") + ")"
            )
            # 子查询内也限定会话，去掉 FTS 回退后仍由外层 session 条件兜底。
            where.append(sub_sql)
            ftsparams: list[Any] = [match] + ([session] if session else [])
        else:
            ftsparams = []
        sql = (
            "SELECT s.archive_id,s.session,s.body,s.people_text,s.people_ids,"
            "s.archived_at,s.message_ts,s.has_image,s.materialized,"
            "r.status,r.error,r.doc FROM v2_search s LEFT JOIN v2_archives r ON r.id=s.archive_id"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += (
            " ORDER BY COALESCE(NULLIF(s.message_ts,0), s.archived_at) DESC,"
            " s.archived_at DESC, s.archive_id DESC"
        )
        if limit:
            sql += " LIMIT ?"
        with self._db() as conn:
            try:
                if use_fts:
                    # 位置参数顺序：where 前面的条件、FTS 子查询内 MATCH 与（session）。
                    rows = conn.execute(sql, params + ftsparams + ([limit] if limit else [])).fetchall()
                else:
                    rows = conn.execute(sql, params + ([limit] if limit else [])).fetchall()
            except sqlite3.OperationalError:
                if not use_fts:
                    raise
                plain_where = [w for w in where if "v2_fts" not in w]
                p_sql = (
                    "SELECT s.archive_id,s.session,s.body,s.people_text,s.people_ids,"
                    "s.archived_at,s.message_ts,s.has_image,s.materialized,"
                    "r.status,r.error,r.doc FROM v2_search s LEFT JOIN v2_archives r ON r.id=s.archive_id"
                )
                if plain_where:
                    p_sql += " WHERE " + " AND ".join(plain_where)
                p_sql += (
                    " ORDER BY COALESCE(NULLIF(s.message_ts,0), s.archived_at) DESC,"
                    " s.archived_at DESC, s.archive_id DESC"
                )
                if limit:
                    p_sql += " LIMIT ?"
                rows = conn.execute(p_sql, params + ([limit] if limit else [])).fetchall()
        out: list[SearchHit] = []
        for row in rows:
            try:
                doc = json.loads(row["doc"] or "{}")
            except (TypeError, ValueError):
                doc = {}
            out.append(
                SearchHit(
                    archive_id=str(row["archive_id"]), session=str(row["session"]),
                    body=str(row["body"] or ""), people_names=str(row["people_text"] or "").splitlines(),
                    people_ids=str(row["people_ids"] or "").splitlines(),
                    archived_at=float(row["archived_at"] or 0),
                    message_ts=int(row["message_ts"] or 0),
                    has_image=bool(row["has_image"]), materialized=bool(row["materialized"]),
                    status=str(row["status"] or "legacy"), error=str(row["error"] or ""),
                    doc=doc if isinstance(doc, dict) else {},
                )
            )
        return out


def _is_direct_shape(doc: dict) -> bool:
    from .render import is_pure_image_message

    return is_pure_image_message(doc)
