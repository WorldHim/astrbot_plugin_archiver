"""标准化消息文档：把 OneBot 原始分段转成可持久化、可渲染的文档。

文档只存可信结构：文本、提及、显式占位块、图片资源摘要、嵌套转发节点。
不存远程地址作为发送依赖。每一张图片都会立即读取并校验原始字节，失败即拒绝。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .constants import PLACEHOLDER_AT_UNKNOWN, PLACEHOLDER_EMPTY

# 未渲染类型统一用稳定的占位标签，不伪装成文字内容；保存后仍保留该提示。
UNRENDERABLE_LABELS = {
    "record": "[语音未渲染]",
    "video": "[视频未渲染]",
    "file": "[文件未渲染]",
    "contact": "[推荐联系人未渲染]",
    "music": "[音乐卡片未渲染]",
    "json": "[卡片消息未渲染]",
    "xml": "[卡片消息未渲染]",
    "poke": "[戳一戳未渲染]",
    "dice": "[骰子未渲染]",
    "rps": "[猜拳未渲染]",
    "location": "[位置未渲染]",
    "redbag": "[红包未渲染]",
    "shop": "[商品未渲染]",
    "share": "[链接分享未渲染]",
    "markdown": "[Markdown 未渲染]",
    "face": "[表情未渲染]",
    "mface": "[表情未渲染]",
}

MAX_DEPTH = 8


class DocumentError(RuntimeError):
    """消息不能形成可信快照（缺字段、缺素材、无法下载等），本次不保存。"""


@dataclass
class ParsedMessage:
    doc: dict
    images: dict[str, bytes] = field(default_factory=dict)   # 摘要 -> 原图字节
    infos: dict[str, Any] = field(default_factory=dict)      # 摘要 -> ImageInfo


def timestamp(value: Any) -> int:
    try:
        n = int(float(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0
    if n > 10_000_000_000:
        n //= 1000
    return n if n > 0 else 0


def _cq_segments(text: str) -> list[dict]:
    """兼容 CQ 字符串 post-format；正常 array 推荐路径不经过这里。"""
    pattern = re.compile(r"\[CQ:([a-zA-Z0-9_]+)((?:,[^,\]]+=[^\]]*)*)\]")
    out: list[dict] = []

    def unescape(s: str) -> str:
        return (
            s.replace("&#91;", "[").replace("&#93;", "]")
            .replace("&#44;", ",").replace("&amp;", "&")
        )

    pos = 0
    for match in pattern.finditer(text):
        if match.start() > pos:
            out.append({"type": "text", "data": {"text": unescape(text[pos:match.start()])}})
        data: dict[str, str] = {}
        for item in match.group(2).split(","):
            if "=" in item:
                key, val = item.split("=", 1)
                data[key] = unescape(val)
        out.append({"type": match.group(1), "data": data})
        pos = match.end()
    if pos < len(text):
        out.append({"type": "text", "data": {"text": unescape(text[pos:])}})
    return out


FetchImage = Callable[[dict[str, Any]], Awaitable[bytes]]
FetchForward = Callable[[str], Awaitable[dict[str, Any]]]
ProbeImage = Callable[[bytes], Any]


class _Builder:
    def __init__(self, fetch_image: FetchImage, fetch_forward: FetchForward, probe: ProbeImage):
        self.fetch_image = fetch_image
        self.fetch_forward = fetch_forward
        self.probe = probe

    async def message(self, raw: dict[str, Any], depth: int = 0) -> ParsedMessage:
        """标准消息（来自 get_msg 或嵌套节点）转文档。"""
        if not isinstance(raw, dict):
            raise DocumentError("原始消息格式错误")
        sender = raw.get("sender") if isinstance(raw.get("sender"), dict) else {}
        sender_id = str(sender.get("user_id") or raw.get("user_id") or "").strip()
        name = str(sender.get("card") or sender.get("nickname") or raw.get("nickname") or "").strip()
        doc: dict[str, Any] = {
            "kind": "message",
            "sender": {"id": sender_id, "name": name or sender_id or "未知用户"},
            "timestamp": timestamp(raw.get("time") or raw.get("timestamp")),
            "content": [],
        }
        parsed = ParsedMessage(doc=doc)
        content = raw.get("message")
        if content is None:
            content = raw.get("content")
        if isinstance(content, str):
            content = _cq_segments(content)
        if not isinstance(content, list):
            raise DocumentError("消息缺少可解析的消息段")
        await self._segments(parsed, doc["content"], content, depth)
        return parsed

    async def forward(
        self, raw: dict[str, Any], sender: dict[str, str], ts: int, depth: int
    ) -> ParsedMessage:
        """合并转发外层文档。children 为节点列表，块可递归嵌套。"""
        if depth > MAX_DEPTH:
            raise DocumentError(f"合并转发嵌套超过 {MAX_DEPTH} 层，未保存")
        messages = raw.get("messages") or raw.get("message") or raw.get("nodes")
        if not isinstance(messages, list) or not messages:
            raise DocumentError("合并转发没有可读取的子消息")
        doc: dict[str, Any] = {
            "kind": "forward",
            "sender": {"id": str(sender.get("id") or ""), "name": str(sender.get("name") or "合并转发")},
            "timestamp": int(ts),
            "children": [],
            "content": [],
        }
        parsed = ParsedMessage(doc=doc)
        for node_raw in messages:
            if not isinstance(node_raw, dict):
                raise DocumentError("合并转发子消息格式错误")
            node = self._unwrap_node(node_raw)
            if depth + 1 > MAX_DEPTH:
                raise DocumentError(f"合并转发嵌套超过 {MAX_DEPTH} 层，未保存")
            built = await self.message(node, depth)
            # 节点文档没有 kind 差异，直接复用 message 的形状；父级 blocks 只放
            # forward/placeholder/text/image，节点的 sender/timestamp 独立保存。
            doc["children"].append(built.doc)
            parsed.images.update(built.images)
            parsed.infos.update(built.infos)
        return parsed

    @staticmethod
    def _unwrap_node(raw: dict[str, Any]) -> dict[str, Any]:
        """兼容 get_forward_msg 的多种节点形状与 OneBot Node 导出。"""
        data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
        if data and ("content" in data or "message" in data or "user_id" in data):
            return {
                "sender": {
                    "user_id": data.get("user_id") or data.get("uin") or "",
                    "nickname": data.get("nickname") or data.get("name") or "",
                },
                "message": data.get("content") or data.get("message"),
                "time": raw.get("time") or data.get("time") or 0,
            }
        if "sender" not in raw and ("nickname" in raw or "user_id" in raw or "uin" in raw):
            return {
                "sender": {
                    "user_id": raw.get("user_id") or raw.get("uin") or "",
                    "nickname": raw.get("nickname") or raw.get("name") or "",
                },
                "message": raw.get("message") if raw.get("message") is not None else raw.get("content"),
                "time": raw.get("time") or 0,
            }
        return raw

    async def _segments(
        self,
        parsed: ParsedMessage,
        target: list[dict[str, Any]],
        segments: list[Any],
        depth: int,
    ) -> None:
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            kind = str(seg.get("type") or "").strip().lower()
            data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if kind == "text":
                text = str(data.get("text") or "")
                if text:
                    target.append({"type": "text", "text": text})
            elif kind == "image":
                await self._image(parsed, target, data)
            elif kind == "at":
                qq = str(data.get("qq") or "").strip()
                if qq == "all":
                    name = "全体成员"
                else:
                    name = str(data.get("name") or "").strip() or qq or PLACEHOLDER_AT_UNKNOWN.lstrip("@")
                target.append({"type": "mention", "id": qq, "name": name})
            elif kind == "forward":
                if depth + 1 > MAX_DEPTH:
                    raise DocumentError(f"合并转发嵌套超过 {MAX_DEPTH} 层，未保存")
                fid = str(data.get("id") or data.get("resid") or "").strip()
                if not fid:
                    raise DocumentError("合并转发段缺少编号，未保存")
                fetched = await self.fetch_forward(fid)
                nested = await self.forward(fetched, {"id": "", "name": "合并转发"}, 0, depth + 1)
                parsed.images.update(nested.images)
                parsed.infos.update(nested.infos)
                target.append({"type": "forward", "children": nested.doc["children"]})
            else:
                target.append(
                    {"type": "placeholder", "label": UNRENDERABLE_LABELS.get(kind, f"[未渲染类型：{kind or '未知'}]")}
                )
        if not target:
            target.append({"type": "placeholder", "label": PLACEHOLDER_EMPTY})

    async def _image(self, parsed: ParsedMessage, target: list[dict[str, Any]], data: dict[str, Any]) -> None:
        try:
            raw = await self.fetch_image(data)
        except Exception as exc:  # noqa: BLE001
            raise DocumentError(f"图片下载/读取失败，未保存：{exc}") from exc
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            raise DocumentError("图片下载结果为空，未保存")
        data_bytes = bytes(raw)
        try:
            info = self.probe(data_bytes)
        except Exception as exc:  # noqa: BLE001
            raise DocumentError(f"图片无法解码，未保存：{exc}") from exc
        digest = hashlib.sha256(data_bytes).hexdigest()
        existing = parsed.images.get(digest)
        if existing is not None and existing != data_bytes:
            raise DocumentError("资源摘要冲突")
        parsed.images[digest] = data_bytes
        parsed.infos[digest] = info
        target.append({"type": "image", "resource": digest})


async def extract_message(
    raw: dict[str, Any],
    *,
    fetch_image: FetchImage,
    fetch_forward: FetchForward,
    probe: ProbeImage,
) -> ParsedMessage:
    """解析 get_msg 返回对象。直接返回合并转发数据时也产出 forward 文档。"""
    builder = _Builder(fetch_image, fetch_forward, probe)
    if isinstance(raw, dict):
        messages = raw.get("messages") or raw.get("nodes")
        if not isinstance(raw.get("message"), list) and isinstance(messages, list) and messages:
            return await builder.forward(raw, {"id": "", "name": "合并转发"}, timestamp(raw.get("time")), 0)
    return await builder.message(raw)
