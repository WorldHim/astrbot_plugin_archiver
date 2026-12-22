"""合并转发的本地快照：冻结为发送节点，重放只依赖本地原件。

保存时把标准化 ``forward`` 文档展开成 OneBot 合并转发的平面节点列表（文字、
提及、占位与图片摘要），调用时由本地 ``v2/originals`` 的字节重新编码为
``base64://``，不引用原消息 ID、不访问远端 URL，所以原转发被删除也能发送。
"""
from __future__ import annotations

import base64
from typing import Any, Callable, Mapping

FORWARD_PAYLOAD_VERSION = 1
INFO_NODE_NAME = "语录档案"


class ForwardPayloadError(RuntimeError):
    """快照结构不合法或缺素材；给用户看的失败，不退回旧发送方式。"""


def normalize_forward_message(doc: dict[str, Any]) -> dict[str, Any] | None:
    """把「只含一个或多个转发段」的普通消息规范化为 forward 文档。

    保留外层发送人与时间；其余普通消息（含文字、图片等）返回 None，仍走
    普通消息渲染路径。占位/转发混合的消息不算纯转发。
    """
    if not isinstance(doc, dict):
        return None
    if str(doc.get("kind") or "message") == "forward":
        return doc
    blocks = [b for b in (doc.get("content") or []) if isinstance(b, dict)]
    meaningful = [
        b for b in blocks
        if not (b.get("type") == "text" and not str(b.get("text") or "").strip())
    ]
    if not meaningful or not all(b.get("type") == "forward" for b in meaningful):
        return None
    children: list[dict[str, Any]] = []
    for block in meaningful:
        for child in block.get("children") or []:
            if isinstance(child, dict):
                children.append(child)
    if not children:
        return None
    out = dict(doc)
    out["kind"] = "forward"
    out["sender"] = dict(doc.get("sender") or {})
    out["timestamp"] = int(doc.get("timestamp") or 0)
    out["children"] = children
    out["content"] = []
    return out


def _clean_block(block: Any) -> dict[str, Any] | None:
    if not isinstance(block, dict):
        return None
    kind = block.get("type")
    if kind == "text":
        text = str(block.get("text") or "")
        if not text.strip():
            return None
        return {"type": "text", "text": text}
    if kind == "mention":
        return {
            "type": "mention",
            "id": str(block.get("id") or ""),
            "name": str(block.get("name") or block.get("id") or ""),
        }
    if kind == "placeholder":
        return {"type": "placeholder", "label": str(block.get("label") or "[未渲染内容]")}
    if kind == "image":
        resource = str(block.get("resource") or "")
        return {"type": "image", "resource": resource} if resource else None
    return None


def build_forward_release(doc: dict[str, Any]) -> dict[str, Any]:
    """把 forward 文档冻结为本地快照：messages 为平面节点列表。

    嵌套转发按出现位置深度优先展开，保留每条真实发送人、时间与图片；末尾
    追加一条“语录档案”编号节点，与 v1 的转发内容结构一致。
    """
    if not isinstance(doc, dict) or str(doc.get("kind") or "") != "forward":
        raise ForwardPayloadError("只有合并转发文档可以生成转发快照")
    messages: list[dict[str, Any]] = []
    empty_placeholder = {"type": "placeholder", "label": "[无内容]"}

    def emit_node(node: dict[str, Any], depth: int) -> None:
        if not isinstance(node, dict):
            return
        sender = node.get("sender") if isinstance(node.get("sender"), dict) else {}
        meta = {
            "sender_id": str(sender.get("id") or ""),
            "sender_name": str(sender.get("name") or "未知用户"),
            "time": int(node.get("timestamp") or 0),
        }
        blocks = [b for b in (node.get("content") or []) if isinstance(b, dict)]
        buf: list[dict[str, Any]] = []
        emitted = False

        def flush() -> None:
            nonlocal emitted
            if buf:
                messages.append({**meta, "content": list(buf)})
                buf.clear()
                emitted = True

        for block in blocks:
            if block.get("type") == "forward":
                flush()
                emit_children(block.get("children") or [], depth + 1)
                continue
            cleaned = _clean_block(block)
            if cleaned is not None:
                buf.append(cleaned)
        flush()
        if not emitted:
            messages.append({**meta, "content": [dict(empty_placeholder)]})

    def emit_children(children: Any, depth: int) -> None:
        if depth > 16:
            raise ForwardPayloadError("合并转发嵌套过深，无法生成转发快照")
        for child in children or []:
            emit_node(child, depth)

    emit_children(doc.get("children") or [], 0)
    if not messages:
        raise ForwardPayloadError("合并转发没有可发送的子消息")
    code = str(doc.get("id") or "")[:8]
    messages.append({
        "sender_id": "", "sender_name": INFO_NODE_NAME, "time": 0,
        "content": [{"type": "text", "text": f"编号：{code}"}],
    })
    return {"version": FORWARD_PAYLOAD_VERSION, "messages": messages}


def _image_digests(payload: Mapping[str, Any]) -> list[str]:
    out: list[str] = []

    def walk(blocks: Any) -> None:
        for block in blocks or []:
            if isinstance(block, dict) and block.get("type") == "image" and block.get("resource"):
                out.append(str(block["resource"]))

    for node in payload.get("messages") or []:
        if isinstance(node, dict):
            walk(node.get("content") or [])
    return out


def payload_images(payload: Mapping[str, Any]) -> list[str]:
    """快照引用到的图片摘要（按顺序、可重复）。"""
    return _image_digests(payload)


def to_onebot_messages(
    payload: Mapping[str, Any],
    images: Mapping[str, bytes],
    on_missing: Callable[[str], Exception] | None = None,
) -> list[dict[str, Any]]:
    """把本地快照转为 OneBot v11 ``messages`` 参数（图片 base64 内嵌）。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
        raise ForwardPayloadError("转发快照格式错误")
    out: list[dict[str, Any]] = []
    for node in payload["messages"]:
        if not isinstance(node, dict):
            continue
        content: list[dict[str, Any]] = []
        for block in node.get("content") or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                content.append({"type": "text", "data": {"text": str(block.get("text") or "")}})
            elif kind == "mention":
                data: dict[str, Any] = {"qq": str(block.get("id") or "")}
                if block.get("name"):
                    data["name"] = str(block["name"])
                content.append({"type": "at", "data": data})
            elif kind == "placeholder":
                content.append({"type": "text", "data": {"text": str(block.get("label") or "")}})
            elif kind == "image":
                digest = str(block.get("resource") or "")
                data_bytes = images.get(digest)
                if data_bytes is None:
                    exc = on_missing(digest) if on_missing else ForwardPayloadError("转发图片原件缺失，无法发送")
                    raise exc
                payload_b64 = base64.b64encode(data_bytes).decode("ascii")
                content.append({"type": "image", "data": {"file": "base64://" + payload_b64}})
        if not content:
            content.append({"type": "text", "data": {"text": "[无内容]"}})
        out.append({
            "type": "node",
            "data": {
                "user_id": str(node.get("sender_id") or "0"),
                "nickname": str(node.get("sender_name") or "未知用户"),
                "time": int(node.get("time") or 0),
                "content": content,
            },
        })
    if not out:
        raise ForwardPayloadError("转发快照没有可发送的节点")
    return out


def apply_info_sender(messages: list[dict[str, Any]], user_id: str) -> list[dict[str, Any]]:
    """给末尾「语录档案」信息节点补上发送者 QQ 号，避免 user_id=0 时无头像。

    只改发送时的节点副本，不回写本地快照；其他节点和真实发送人保持原样。
    """
    uid = str(user_id or "").strip()
    if not uid or uid == "0":
        return messages
    out: list[dict[str, Any]] = []
    for message in messages:
        item = dict(message)
        data = item.get("data")
        if (isinstance(data, dict) and data.get("nickname") == INFO_NODE_NAME
                and str(data.get("user_id") or "") in ("", "0")):
            data = dict(data)
            data["user_id"] = uid
            item["data"] = data
        out.append(item)
    return out


def payload_node_count(payload: Mapping[str, Any]) -> int:
    return len(payload.get("messages") or []) if isinstance(payload, dict) else 0
