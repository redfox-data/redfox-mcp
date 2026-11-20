"""按词面检索能力目录。不按语意扩展，没有匹配就不拿别的能力顶上。

本包只开放同步数据查询：异步任务（AI 搜索、视频文案提取等）和实时接口
不进目录，在 load_catalog 处统一过滤；目录文件与 redfox-qwen-mcp 同源，
更新时用 scripts/extract_catalog.py 重新生成再覆盖。

打分按字段分层：能力名命中权重最高、摘要次之、参数名最低；「搜索」「获取」
这类泛词降权，让「评论」「榜单」这类实词主导排序，避免一句正常中文把
十几个能力拉成同分。
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

FIND_LIMIT = 6
DESCRIBE_LIMIT = 10
QUERY_MAX = 200
# 只有沾到一个二字词的候选不许进 matches（如整句无意义、只蹭到「视频」
# 两个字的查询），保证 matches 里每条都有实词级别的命中。
MIN_SCORE = 4

# 基础测试渠道只开放数据查询：AI 生成 / AI 搜索 / 工具类平台不进目录。
# 头条的全部接口都是实时接口（目录里带「实时」标记），整平台一并关闭，
# 让 find(platform=头条) 直接报错并列出可用平台，而不是返回空匹配。
DISABLED_PLATFORMS = frozenset({"ai_gen", "ai_search", "tools", "toutiao"})


def _is_realtime(item: dict[str, Any]) -> bool:
    text = f"{item.get('name_zh', '')}{item.get('summary_zh', '')}"
    return "实时" in text


def _keep(item: dict[str, Any]) -> bool:
    if item["platform"] in DISABLED_PLATFORMS:
        return False
    if item["kind"] in {"async", "upload"}:
        return False
    return not _is_realtime(item)


# 长的别名放前面，避免「微信视频号」被截成公众号。
PLATFORM_ALIASES: list[tuple[str, list[str]]] = [
    ("wechat_channels", ["wechat_channels", "wechat-channels", "微信视频号", "视频号"]),
    ("xiaohongshu", ["xiaohongshu", "小红书", "红书", "xhs"]),
    ("wechat", ["wechat", "微信公众号", "公众号"]),
    ("bilibili", ["bilibili", "哔哩哔哩", "b站"]),
    ("kuaishou", ["kuaishou", "快手"]),
    ("toutiao", ["toutiao", "今日头条", "头条"]),
    ("douyin", ["douyin", "抖音"]),
    ("tiktok", ["tiktok"]),
    ("instagram", ["instagram", "ins"]),
    ("twitter", ["twitter", "推特"]),
    ("youtube", ["youtube", "油管"]),
    ("ai_search", ["ai_search", "ai搜索", "ai 搜索", "联网搜索"]),
    ("ai_gen", ["ai_gen", "ai生成", "ai 生成", "文生图"]),
    ("auto", ["懂车帝", "汽车之家", "易车", "汽车", "auto"]),
    ("tools", ["下载", "上传", "tools"]),
]

SYNONYMS = {
    "video": ["视频", "作品"],
    "videos": ["视频", "作品"],
    "work": ["作品"],
    "works": ["作品"],
    "article": ["文章", "作品"],
    "articles": ["文章", "作品"],
    "note": ["笔记"],
    "notes": ["笔记"],
    "comment": ["评论"],
    "comments": ["评论"],
    "user": ["用户", "账号"],
    "users": ["用户", "账号"],
    "account": ["账号", "用户"],
    "accounts": ["账号"],
    "search": ["搜索"],
    "hot": ["热门"],
    "rank": ["榜"],
    "transcript": ["文案"],
    "download": ["下载"],
    "upload": ["上传"],
    "image": ["图片"],
    "generate": ["生成"],
    "keyword": ["关键词"],
}

STOP = {
    "的", "了", "和", "与", "或", "在", "把", "被", "吗", "呢", "吧", "请", "帮",
    "我", "一下", "一个", "什么", "哪些", "怎么", "如何", "这个", "那个",
    "the", "a", "an", "of", "on", "for", "to", "and", "in", "with",
}

# 泛词：单独出现时几乎不构成意图（几乎每条摘要都有「搜索/获取/数据」）。
# 命中能力名给低分、命中摘要只给象征分，让区分度高的实词决定谁排前面。
COMMON_WORDS = {
    "搜索", "查询", "获取", "查找", "查看", "看看", "找到", "帮查",
    "热门", "热度", "排行", "数据", "信息", "内容", "推荐",
}

_CJK = re.compile(r"[\u4e00-\u9fff]+")
_LATIN = re.compile(r"[a-z0-9_]+")


def load_catalog() -> list[dict[str, Any]]:
    path = Path(__file__).with_name("catalog.json")
    items = json.loads(path.read_text())
    return [item for item in items if _keep(item)]


@lru_cache(maxsize=1)
def by_id() -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in load_catalog()}


def _id_hay(item: dict[str, Any]) -> str:
    return f"{item['id']} {item['legacy_tool']} {item['name_en']}".lower()


def _param_hay(item: dict[str, Any]) -> str:
    return " ".join(p["name"] for p in item["params"]).lower()


def _latin_tokens(text: str) -> list[str]:
    return [tok for tok in _LATIN.findall(text.lower()) if tok not in STOP and len(tok) >= 3]


def _cjk_segments(text: str) -> list[str]:
    return [seg for seg in _CJK.findall(text) if seg not in STOP and len(seg) >= 2]


def _alias_in(alias: str, remaining: str, raw: str) -> bool:
    if alias.isascii():
        return re.search(rf"(?<![a-z0-9]){re.escape(alias.lower())}(?![a-z0-9])", remaining) is not None
    # 中英混排的写法（「AI 搜索」）在大小写和空格上不稳定，统一按小写包含
    return alias.lower() in raw.lower()


def _platforms_in(text: str, *, include_disabled: bool = False) -> list[str]:
    found: list[str] = []
    remaining = text.lower()
    raw = text
    for platform, aliases in PLATFORM_ALIASES:
        if platform in DISABLED_PLATFORMS and not include_disabled:
            continue
        for alias in aliases:
            if _alias_in(alias, remaining, raw):
                found.append(platform)
                break
    # 保持顺序、去重
    seen: list[str] = []
    for name in found:
        if name not in seen:
            seen.append(name)
    return seen


def _probe_hit(probe: str, hay: str, hay_low: str) -> bool:
    if probe.isascii():
        return probe.lower() in hay_low
    return probe in hay


def _seg_probes(seg: str) -> list[str]:
    """目录里能力名习惯写「榜」而不是「榜单」，尾缀归一后两种写法都能命中。"""
    probes = [seg]
    for suffix, replacement in (("榜单", "榜"), ("排行榜", "榜")):
        if seg.endswith(suffix):
            stripped = seg[: -len(suffix)] + replacement
            if stripped not in probes:
                probes.append(stripped)
            break
    return probes


def _score_cjk(seg: str, item: dict[str, Any]) -> int:
    name = item["name_zh"]
    summary = item["summary_zh"]
    common = seg in COMMON_WORDS
    probes = _seg_probes(seg)
    for probe in probes:
        if probe in name:
            return 2 if common else 10 + len(probe)
    for probe in probes:
        if probe in summary:
            return 1 if common else 5 + len(probe)
    hits = 0
    for probe in probes:
        for i in range(len(probe) - 1):
            bigram = probe[i:i + 2]
            if bigram in name:
                hits += 2
            elif bigram in summary:
                hits += 1
    return hits


def _score(latin: list[str], cjk: list[str], item: dict[str, Any]) -> int:
    name = item["name_zh"]
    name_low = name.lower()
    summary_low = item["summary_zh"].lower()
    id_hay = _id_hay(item)
    param_hay = _param_hay(item)
    score = 0
    for token in latin:
        probes = [token, *SYNONYMS.get(token, [])]
        if any(_probe_hit(p, id_hay, id_hay) for p in probes):
            score += 6
            if token in item["id"].lower() or token in item["legacy_tool"]:
                score += 4
        if any(_probe_hit(p, name, name_low) for p in probes):
            score += 3
        elif any(_probe_hit(p, item["summary_zh"], summary_low) for p in probes):
            score += 2
        if any(_probe_hit(p, item["summary_zh"], summary_low) for p in probes) and token in param_hay:
            score += 1
    for seg in cjk:
        score += _score_cjk(seg, item)
    # 整句奖励：去掉平台名后的查询主体完整出现在能力名里，说明用户话术
    # 直接对上了这条能力，压过只沾到个别词的候选。
    subject = "".join(cjk)
    if len(cjk) >= 1 and len(subject) >= 3 and subject in name:
        score += 8
    return score


def example_call(item: dict[str, Any]) -> dict[str, Any]:
    placeholders = {
        "keyword": "咖啡",
        "inquiry_text": "露营咖啡",
        "url": "https://example.com/article",
    }
    names = [p["name"] for p in item["params"] if p.get("required")]
    if item.get("one_of"):
        names = [item["one_of"][0]]
    arguments = {name: placeholders.get(name, f"<{name}>") for name in names}
    return {"capability": item["id"], "arguments": arguments}


def _card(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item["id"],
        "name": {"zh": item["name_zh"], "en": item["name_en"]},
        "summary": item["summary_zh"],
        "platform": item["platform"],
        "category": item["category"],
        "kind": item["kind"],
        "required": [p["name"] for p in item["params"] if p.get("required")],
        "one_of": item.get("one_of") or [],
        "legacy_tool": item["legacy_tool"],
        "example": example_call(item),
    }


def resolve_platform(value: str) -> str | None:
    text = value.strip()
    if not text:
        return None
    for platform, aliases in PLATFORM_ALIASES:
        if platform in DISABLED_PLATFORMS:
            continue
        if text == platform or text.lower() in {a.lower() for a in aliases}:
            return platform
    return None


def find(query: str = "", platform: str = "", category: str = "") -> dict[str, Any]:
    query = (query or "").strip()
    if len(query) > QUERY_MAX:
        return {"error": "invalid_argument", "message": f"query 最长 {QUERY_MAX} 个字符"}
    catalog = load_catalog()
    explicit = resolve_platform(platform) if platform else None
    if platform and explicit is None:
        return {
            "error": "invalid_argument",
            "message": f"不认识的平台 {platform}",
            "platforms": [name for name, _ in PLATFORM_ALIASES if name not in DISABLED_PLATFORMS],
        }
    if category and category not in {"social", "auto"}:
        return {"error": "invalid_argument", "message": "category 只能是 social、auto"}
    if not query and not explicit and not category:
        return {"error": "invalid_argument", "message": "至少给 query 或 platform"}

    detected = _platforms_in(query) if query else []
    chosen = explicit
    if chosen is None and len(detected) == 1:
        chosen = detected[0]

    pool = catalog
    if chosen:
        pool = [item for item in pool if item["platform"] == chosen]
    if category:
        pool = [item for item in pool if item["category"] == category]

    scored_query = query
    if chosen:
        aliases = next(items for name, items in PLATFORM_ALIASES if name == chosen)
        for alias in sorted(aliases, key=len, reverse=True):
            scored_query = re.sub(re.escape(alias), " ", scored_query, flags=re.IGNORECASE)
    latin = [tok for tok in _latin_tokens(scored_query) if resolve_platform(tok) is None]
    cjk = _cjk_segments(scored_query)

    ranked: list[tuple[int, dict[str, Any]]] = []
    if latin or cjk:
        for item in pool:
            score = _score(latin, cjk, item)
            if score >= MIN_SCORE:
                ranked.append((score, item))
        ranked.sort(key=lambda pair: (-pair[0], pair[1]["id"]))

    matches = [_card(item) for _, item in ranked[:FIND_LIMIT]]
    unknown = []
    for token in latin + cjk:
        if token in unknown or token in STOP:
            continue
        if not _known(token, catalog):
            unknown.append(token)

    nearest: list[dict[str, Any]] = []
    if not matches and chosen:
        platform_items = [item for item in catalog if item["platform"] == chosen]
        # 按同一套打分排序后再截断，最贴近查询的能力排前面，
        # 不再平铺整个平台让 agent 自己从头扫。
        platform_items.sort(key=lambda item: (-_score(latin, cjk, item), item["id"]))
        nearest = [
            {
                "id": item["id"],
                "name": {"zh": item["name_zh"], "en": item["name_en"]},
                "summary": item["summary_zh"],
            }
            for item in platform_items[:FIND_LIMIT]
        ]

    result = {
        "matches": matches,
        "platforms": [chosen] if chosen else detected,
        "unknown": unknown,
        "nearest": nearest,
    }
    # 查询点名了不开放的平台（头条实时、AI 搜索、AI 生成、工具类）时明说，
    # 让 agent 直接告知用户本渠道不提供，而不是反复换词重试。
    unavailable = _platforms_in(query, include_disabled=True) if query else []
    if unavailable:
        result["unavailable_platforms"] = unavailable
    return result


def _known(token: str, catalogs: list[dict[str, Any]]) -> bool:
    probes = [token, *SYNONYMS.get(token, [])]
    for item in catalogs:
        fields = (
            _id_hay(item),
            item["legacy_tool"],
            item["name_zh"],
            item["name_en"],
            item["summary_zh"],
            _param_hay(item),
        )
        for probe in probes:
            for field in fields:
                if _probe_hit(probe, field, field.lower()):
                    return True
    return False


def describe(ids: list[str]) -> dict[str, Any]:
    if not ids or len(ids) > DESCRIBE_LIMIT:
        return {"error": "invalid_argument", "message": f"ids 需要 1 到 {DESCRIBE_LIMIT} 个能力编号"}
    found = []
    missing = []
    for cap_id in ids:
        item = by_id().get(cap_id)
        if item is None:
            missing.append(cap_id)
            continue
        found.append({
            "id": item["id"],
            "platform": item["platform"],
            "category": item["category"],
            "kind": item["kind"],
            "name": {"zh": item["name_zh"], "en": item["name_en"]},
            "summary": item["summary_zh"],
            "legacy_tool": item["legacy_tool"],
            "params": item["params"],
            "one_of": item.get("one_of") or [],
            "async": item["kind"] == "async",
            "example": example_call(item),
        })
    return {"capabilities": found, "missing": missing}
