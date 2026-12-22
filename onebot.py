"""OneBot v11 协议入口（仅 aiocqhttp）。

只收发协议数据；不构造显示文案，不通过文字或合并转发发送存档内容。
原始消息以 ``message_obj.raw_message`` 或消息链的 Reply.id 取得，绝不将
AstrBot 拼接后的 message_str 当作原消息正文。
"""
from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .constants import PLATFORM_NAME


class OneBotError(RuntimeError):
    """OneBot 调用失败；调用方不得将其当成“空消息”。"""


def _action_api(event: Any):
    platform = str(
        getattr(event, "get_platform_name", lambda: "")() or ""
    ).strip().lower()
    if platform != PLATFORM_NAME:
        raise OneBotError("v2 仅支持 aiocqhttp（OneBot v11）平台")
    api = getattr(getattr(event, "bot", None), "api", None)
    call = getattr(api, "call_action", None)
    if not callable(call):
        raise OneBotError("当前 OneBot 连接不支持接口调用")
    return call


def _unwrap(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise OneBotError("OneBot 返回了无法识别的数据")
    if result.get("status") == "failed" or result.get("retcode") not in (None, 0):
        raise OneBotError(
            str(
                result.get("wording")
                or result.get("message")
                or result.get("msg")
                or "OneBot 请求失败"
            )
        )
    data = result.get("data")
    return data if isinstance(data, dict) else result


def _message_id(value: Any) -> str:
    mid = str(value or "").strip()
    if not mid:
        raise OneBotError("OneBot 没有提供消息编号")
    return mid


def _id(value: str) -> int | str:
    value = str(value or "").strip()
    return int(value) if value.isdigit() else value


class OneBotClient:
    """对当前连接与当前会话有界的接口封装。"""

    @staticmethod
    def platform_name(event: Any) -> str:
        return str(
            getattr(event, "get_platform_name", lambda: "")() or ""
        ).strip().lower()

    @staticmethod
    def session(event: Any) -> tuple[str, str]:
        """返回 ("group"|"private", session_id)。

        AstrBot 的 unified_msg_origin 前缀是**平台实例 ID**（例如默认的
        "default"，用户也可自定义），并不是适配器类型名 aiocqhttp；适配器
        类型由 get_platform_name() 判定。这里只解析第二段消息类型与第三段
        会话 ID，不校验实例前缀。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        parts = umo.split(":", 2)
        kinds = {
            "groupmessage": "group",
            "friendmessage": "private",
            "privatemessage": "private",
        }
        # AstrBot 的 MessageType 实际值是 GroupMessage / FriendMessage /
        # OtherMessage；部分旧数据里私聊会话也写作 PrivateMessage，一并兼容。
        if len(parts) == 3 and parts[1].strip().lower() in kinds and parts[2].strip():
            return kinds[parts[1].strip().lower()], parts[2]
        # UMO 缺失/格式异常时按事件自带字段兜底：有群号是群聊，否则按私聊。
        group_id = str(getattr(event, "get_group_id", lambda: "")() or "").strip()
        if group_id:
            return "group", group_id
        sender_id = str(getattr(event, "get_sender_id", lambda: "")() or "").strip()
        if sender_id:
            return "private", sender_id
        raise OneBotError("无法识别的 OneBot 会话")

    @staticmethod
    def raw_event(event: Any) -> dict[str, Any]:
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if isinstance(raw, dict):
            return raw
        dump = getattr(raw, "to_dict", None)
        if callable(dump):
            try:
                data = dump()
            except Exception:  # noqa: BLE001
                data = None
            if isinstance(data, dict):
                return data
        return {}

    @staticmethod
    def _message_payload(data: dict[str, Any]) -> dict[str, Any]:
        # A successful get_msg must carry a message array; accepting an empty
        # envelope would later be mistaken for "message has no content".
        if not isinstance(data, dict):
            raise OneBotError("get_msg 返回了无法识别的数据")
        payload = data
        if "message" not in payload and isinstance(payload.get("data"), dict):
            payload = payload["data"]
        if not isinstance(payload.get("message"), (list, str)):
            raise OneBotError("get_msg 没有返回消息内容")
        return payload

    @classmethod
    async def fetch_message(cls, event: Any, message_id: str) -> dict[str, Any]:
        mid = str(message_id or "").strip()
        if not mid:
            raise OneBotError("被回复的消息没有编号")
        action = _action_api(event)
        try:
            return cls._message_payload(
                _unwrap(await action("get_msg", message_id=_id(mid)))
            )
        except OneBotError:
            raise
        except Exception as first:
            if not mid.isdigit():
                raise OneBotError(f"get_msg 调用失败：{first}") from first
            # 少数协议端只接受字符串 ID；同一动作、同一对象，不换对象查询。
            try:
                return cls._message_payload(
                    _unwrap(await action("get_msg", message_id=mid))
                )
            except Exception as exc:
                raise OneBotError(f"get_msg 调用失败：{exc}") from exc

    @classmethod
    async def fetch_forward(cls, event: Any, forward_id: str) -> dict[str, Any]:
        fid = str(forward_id or "").strip()
        if not fid:
            raise OneBotError("合并转发缺少编号")
        action = _action_api(event)
        errors: list[str] = []
        for key in ("message_id", "id"):
            try:
                data = _unwrap(await action("get_forward_msg", **{key: fid}))
                messages = data.get("messages") or data.get("message") or data.get("nodes")
                if not isinstance(messages, list) or not messages:
                    raise OneBotError("合并转发没有子消息")
                return {"messages": messages, "time": data.get("time") or 0}
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc))
        raise OneBotError("get_forward_msg 调用失败：" + "；".join(errors[-2:]))

    @classmethod
    async def send_images(cls, event: Any, paths: list[str]) -> str:
        """发送一条只包含图片的消息；不通过框架文字/转发回退。"""
        if not paths:
            raise OneBotError("没有可发送的存档图片")
        action = _action_api(event)
        kind, target = cls.session(event)
        # 用 base64:// 传递固化文件内容：不依赖协议端访问 Bot 主机路径，也绝不
        # 让 OneBot 因路径失效重新下载远程 URL。
        segments: list[dict[str, Any]] = []
        for raw_path in paths:
            path = Path(raw_path)
            try:
                payload = base64.b64encode(path.read_bytes()).decode("ascii")
            except OSError as exc:
                raise OneBotError(f"读取存档图片失败：{exc}") from exc
            segments.append(
                {"type": "image", "data": {"file": "base64://" + payload}}
            )
        params: dict[str, Any] = {"message": segments}
        if kind == "group":
            params["group_id"] = _id(target)
            action_name = "send_group_msg"
        else:
            params["user_id"] = _id(target)
            action_name = "send_private_msg"
        try:
            return _message_id(
                _unwrap(await action(action_name, **params)).get("message_id")
            )
        except OneBotError:
            raise
        except Exception as exc:  # noqa: BLE001
            # 不在结果不明的网络异常后自动重试，以免同一批图片发送两次。
            raise OneBotError(f"发送图片失败，未自动重试：{exc}") from exc

    @classmethod
    async def send_forward(cls, event: Any, messages: list[dict[str, Any]]) -> str:
        """以合并转发发送节点快照；只发本地内容，不引用原消息或远端素材。"""
        if not messages:
            raise OneBotError("没有可发送的合并转发节点")
        action = _action_api(event)
        kind, target = cls.session(event)
        params: dict[str, Any] = {"messages": messages}
        if kind == "group":
            params["group_id"] = _id(target)
            action_name = "send_group_forward_msg"
        else:
            params["user_id"] = _id(target)
            action_name = "send_private_forward_msg"
        try:
            return _message_id(
                _unwrap(await action(action_name, **params)).get("message_id")
            )
        except OneBotError:
            raise
        except Exception as exc:  # noqa: BLE001
            # 结果不明的异常后绝不自动重试，避免同一合并转发发两次。
            raise OneBotError(f"发送合并转发失败，未自动重试：{exc}") from exc

    @classmethod
    async def fetch_image(cls, event: Any, segment: dict[str, Any]) -> bytes:
        """读取原始图片字节：协议端本地文件→data://→精确 URL。"""
        data = segment.get("data") if isinstance(segment.get("data"), dict) else {}
        file_value = str(data.get("file") or "").strip()
        path_value = str(data.get("path") or "").strip()
        url = str(data.get("url") or "").strip()
        local_candidates: list[Path] = []
        if path_value:
            local_candidates.append(Path(path_value))
        for candidate in (file_value, url):
            if candidate.startswith("file://"):
                parsed = urlparse(candidate)
                if parsed.scheme == "file":
                    local_candidates.append(Path(unquote(parsed.path)))
        for path in local_candidates:
            try:
                if path.is_file():
                    return await asyncio.to_thread(path.read_bytes)
            except OSError as exc:
                raise OneBotError(f"读取原始图片失败：{exc}") from exc
        if file_value.startswith("base64://"):
            try:
                return base64.b64decode(file_value[len("base64://"):], validate=True)
            except Exception as exc:  # noqa: BLE001
                raise OneBotError("图片 base64 数据损坏") from exc
        if file_value.startswith("data:") and ";base64," in file_value:
            try:
                return base64.b64decode(file_value.split(";base64,", 1)[1], validate=True)
            except Exception as exc:  # noqa: BLE001
                raise OneBotError("图片 data URL 数据损坏") from exc
        http_url = ""
        if url.startswith(("http://", "https://")):
            http_url = url
        elif file_value.startswith(("http://", "https://")):
            http_url = file_value
        if not http_url:
            raise OneBotError("图片没有可下载来源")
        import aiohttp

        try:
            timeout = aiohttp.ClientTimeout(total=30)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(http_url) as response:
                    if response.status != 200:
                        raise OneBotError(f"图片下载返回 HTTP {response.status}")
                    body = await response.read()
            if not body:
                raise OneBotError("图片下载结果为空")
            return body
        except OneBotError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise OneBotError(f"图片下载失败：{exc}") from exc
