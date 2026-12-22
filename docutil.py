"""标准化文档工具：显示名、可检索正文、命中片段与参与人。"""
from __future__ import annotations

import unicodedata
from typing import Any


def _clean(text: Any) -> str:
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n")


def fold(value: str) -> str:
    """大小写及全半角无关归一化（仅用于命中判断，不改变存档原文）。"""
    return unicodedata.normalize("NFKC", _clean(value)).casefold()


def _fold_with_map(text: str) -> tuple[str, list[int]]:
    """归一化并把每个归一化字符映射回原串索引，便于精确截取片段。"""
    out: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(text):
        folded = unicodedata.normalize("NFKC", ch).casefold()
        for c in folded:
            out.append(c)
            index.append(i)
    return "".join(out), index


def segments(doc: dict, *, include_forwards: bool = True) -> list[tuple[str, dict]]:
    """遍历文档中所有展示块（含嵌套转发中的子消息）。"""
    out: list[tuple[str, dict]] = []

    def walk(blocks: Any) -> None:
        for block in blocks or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind in ("text", "mention", "placeholder", "image"):
                out.append((str(kind), block))
            elif kind == "forward" and include_forwards:
                for child in block.get("children") or []:
                    if isinstance(child, dict):
                        walk(child.get("content") or [])

    if str(doc.get("kind")) == "forward":
        for child in doc.get("children") or []:
            if isinstance(child, dict):
                walk(child.get("content") or [])
    else:
        walk(doc.get("content") or [])
    return out


def text_blocks(doc: dict, *, include_placeholders: bool = False) -> list[str]:
    """按文档顺序返回文本块。每条 text 块是独立一块，短语不能跨块拼接。"""
    parts: list[str] = []
    for kind, block in segments(doc):
        if kind == "text":
            parts.append(_clean(block.get("text")))
        elif kind == "mention":
            parts.append("@" + str(block.get("name") or block.get("id") or ""))
        elif kind == "image" and include_placeholders:
            parts.append("[图片]")
        elif kind == "placeholder" and include_placeholders:
            parts.append(str(block.get("label") or ""))
    return [p for p in parts if p]


def matches_body(doc: dict, terms: list[str]) -> bool:
    """所有关键词都要出现在同一个文本块中（逐块命中，不跨子消息拼接）。"""
    blocks = [fold(b) for b in text_blocks(doc)]
    for term in terms:
        needle = fold(term)
        if not any(needle in block for block in blocks):
            return False
    return True


def terms_in_body(doc: dict, terms: list[str]) -> bool:
    """至少一个关键词命中正文块。"""
    blocks = [fold(b) for b in text_blocks(doc)]
    for term in terms:
        needle = fold(term)
        if any(needle in block for block in blocks):
            return True
    return False


def snippet(doc: dict, terms: list[str], width: int = 48) -> str:
    """返回实际命中的那一条文本块的短片段；没有命中返回空串。"""
    needles = [fold(t) for t in terms if t]
    for kind, block in segments(doc):
        if kind not in ("text", "mention"):
            continue
        raw = _clean(block.get("text")) if kind == "text" else "@" + str(block.get("name") or block.get("id") or "")
        compact = " ".join(raw.split())
        folded, index = _fold_with_map(compact)
        position = next((folded.find(n) for n in needles if n and folded.find(n) >= 0), -1)
        if position < 0:
            continue
        orig_index = index[position] if index else 0
        orig_end = index[min(len(index) - 1, position + max(1, len(needles[0])) - 1)]
        start = max(0, orig_index - 16)
        end = min(len(compact), max(orig_end + 1, orig_index + 1) + width)
        piece = compact[start:end]
        if start:
            piece = "…" + piece
        if end < len(compact):
            piece += "…"
        return piece
    return ""


def title(doc: dict) -> tuple[str, str]:
    """返回 (发送人显示名, 类型摘要)。"""
    sender = doc.get("sender") if isinstance(doc.get("sender"), dict) else {}
    name = str(sender.get("name") or sender.get("id") or "未知用户")
    if str(doc.get("kind")) == "forward":
        return name, f"合并转发 {len(doc.get('children') or [])} 条"
    return name, ""


def people_in(doc: dict) -> list[dict[str, str]]:
    """返回文档中出现的人（含合并转发中的发言者）。"""
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(person: Any) -> None:
        if not isinstance(person, dict):
            return
        name, pid = str(person.get("name") or "").strip(), str(person.get("id") or "").strip()
        if not name and not pid:
            return
        key = (name, pid)
        if key not in seen:
            seen.add(key)
            out.append({"name": name, "id": pid})

    if str(doc.get("kind")) == "forward":
        for child in doc.get("children") or []:
            if isinstance(child, dict):
                add(child.get("sender"))
    else:
        add(doc.get("sender"))
    for blocks in (doc.get("content") or []), []:
        for kind, block in segments({"kind": "message", "content": blocks}):
            if kind == "forward":
                for child in block.get("children") or []:
                    if isinstance(child, dict):
                        add(child.get("sender"))
    return out
