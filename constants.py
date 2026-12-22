"""语录插件常量。"""

from __future__ import annotations

# 插件版本(@register 与 metadata.yaml 的 version 保持一致)
PLUGIN_VERSION = "2.0.0"

# 插件唯一识别名(数据目录 data/plugin_data/{PLUGIN_NAME},与 metadata.yaml 的 name 保持一致)
PLUGIN_NAME = "astrbot_plugin_archiver"

# v2 只面向 OneBot v11（AstrBot 的 aiocqhttp 适配器）
PLATFORM_NAME = "aiocqhttp"

# ---------- 消息占位符 ----------

PLACEHOLDER_IMAGE = "[图片]"
PLACEHOLDER_VOICE = "[语音]"
PLACEHOLDER_VIDEO = "[视频]"
PLACEHOLDER_FILE = "[文件]"
PLACEHOLDER_FACE = "[表情]"
PLACEHOLDER_AT_UNKNOWN = "@有人"
PLACEHOLDER_FORWARD = "[转发消息]"
PLACEHOLDER_CHAT_RECORD = "[聊天记录]"
PLACEHOLDER_EMPTY = "[无内容]"
PLACEHOLDER_UNKNOWN_OWNER = "未知用户"

# ---------- 默认配置 ----------

DEFAULT_UPLOAD_PERMISSION = "群员"
DEFAULT_DELETE_PERMISSION = "管理员"
DEFAULT_OWNER_DELETE = True
DEFAULT_TIMEZONE = "Asia/Shanghai"
DEFAULT_SEARCH_PAGE_SIZE = 5
DEFAULT_LLM_SEARCH_ENABLED = False

# 是否允许通过「戳一戳」Bot 触发随机语录
DEFAULT_POKE_TRIGGER = True
