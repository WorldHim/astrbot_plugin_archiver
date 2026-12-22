"""合并转发长图的发言者头像：保存时尽力抓取，失败由渲染器画首字占位。

头像只在保存新转发时抓取一次，像素随后固化进最终 PNG；发送路径不会再下载。
"""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from astrbot.api import logger

AVATAR_URL = "https://q.qlogo.cn/headimg_dl?dst_uin={uin}&spec=100&img_type=jpg"
AVATAR_TIMEOUT = 5.0
AVATAR_TOTAL_TIMEOUT = 20.0
AVATAR_MAX_BYTES = 512 * 1024
AVATAR_CONCURRENCY = 4


def _valid_uin(value: Any) -> str:
    uid = str(value or "").strip()
    return uid if uid.isdigit() and int(uid) > 0 else ""


def collect_avatar_ids(doc: dict[str, Any]) -> list[str]:
    """按出现顺序返回转发文档（含嵌套转发）里所有可抓取的数字 QQ 号。"""
    out: list[str] = []
    seen: set[str] = set()

    def add(uid: str) -> None:
        if uid and uid not in seen:
            seen.add(uid)
            out.append(uid)

    def walk_children(children: Any) -> None:
        for child in children or []:
            if not isinstance(child, dict):
                continue
            sender = child.get("sender") if isinstance(child.get("sender"), dict) else {}
            add(_valid_uin(sender.get("id")))
            walk_blocks(child.get("content") or [])

    def walk_blocks(blocks: Any) -> None:
        for block in blocks or []:
            if isinstance(block, dict) and block.get("type") == "forward":
                walk_children(block.get("children") or [])

    if isinstance(doc, dict):
        walk_children(doc.get("children") or [])
        walk_blocks(doc.get("content") or [])
    return out


async def download_avatar(uin: str, *, timeout: float = AVATAR_TIMEOUT) -> bytes:
    """下载一张头像；失败抛异常，由调用方决定降级为占位图。"""
    import aiohttp

    url = AVATAR_URL.format(uin=uin)
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(timeout=client_timeout) as session:
        async with session.get(url) as response:
            if response.status != 200:
                raise RuntimeError(f"头像下载返回 HTTP {response.status}")
            body = await response.content.read(AVATAR_MAX_BYTES + 1)
    if not body:
        raise RuntimeError("头像下载结果为空")
    if len(body) > AVATAR_MAX_BYTES:
        raise RuntimeError("头像文件过大")
    return body


async def fetch_avatars(
    doc: dict[str, Any],
    *,
    download: Callable[[str], Awaitable[bytes]] | None = None,
) -> dict[str, bytes]:
    """尽力抓取文档里全部发言者的头像；任何失败都只跳过该头像，不抛错。"""
    from .render import RenderError, probe_image

    uids = collect_avatar_ids(doc)
    if not uids:
        return {}
    fetch = download or download_avatar
    semaphore = asyncio.Semaphore(AVATAR_CONCURRENCY)

    async def one(uin: str) -> tuple[str, bytes | None]:
        async with semaphore:
            try:
                data = await fetch(uin)
                if not data or len(data) > AVATAR_MAX_BYTES:
                    raise ValueError("头像数据为空或过大")
                probe_image(data)
                return uin, data
            except (Exception, RenderError) as exc:  # noqa: BLE001
                logger.debug(f"[archiver] avatar fetch failed for {uin}: {exc}")
                return uin, None

    tasks = {uin: asyncio.ensure_future(one(uin)) for uin in uids}
    try:
        done, pending = await asyncio.wait(tasks.values(), timeout=AVATAR_TOTAL_TIMEOUT)
    except BaseException:
        for task in tasks.values():
            task.cancel()
        raise
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
        logger.debug(f"[archiver] avatar fetch timed out for {len(pending)} speaker(s)")
    out: dict[str, bytes] = {}
    for uin, task in tasks.items():
        if task not in done:
            continue
        try:
            _uin, data = task.result()
        except Exception:  # noqa: BLE001
            continue
        if data:
            out[uin] = data
    return out
