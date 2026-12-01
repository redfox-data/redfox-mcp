"""把调用方传入的来源后缀组装成上游使用的 source。"""

from __future__ import annotations

import re
from typing import Any

# 后缀只允许这些字符，避免冒充其它渠道或写入换行。
_CALLER = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def compose_source(channel: str, caller: Any) -> str:
    """未传或非法时只用渠道名。已带「渠道-」前缀时不再拼第二次。"""
    if caller is None:
        return channel
    text = str(caller).strip()
    if not text or not _CALLER.fullmatch(text):
        return channel
    if text == channel or text.startswith(channel + "-"):
        return text
    return f"{channel}-{text}"
