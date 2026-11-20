import unittest

from redfox_basic_mcp.dispatch import CALL_SOURCE, prepare
from redfox_basic_mcp.search import describe, find, load_catalog


class CatalogFilterTests(unittest.TestCase):
    def test_only_sync_data_query_capabilities(self):
        catalog = load_catalog()
        self.assertTrue(catalog)
        for item in catalog:
            self.assertEqual("sync", item["kind"], item["id"])
            self.assertNotIn(item["platform"], {"ai_gen", "ai_search", "tools", "toutiao"}, item["id"])
            self.assertNotIn("实时", item["name_zh"], item["id"])
            self.assertNotIn("实时", item["summary_zh"], item["id"])

    def test_async_and_realtime_are_not_callable(self):
        from redfox_basic_mcp.search import by_id

        for cap_id in (
            "ai_search.kimi",
            "ai_gen.doubao.video.generate",
            "douyin.transcript",
            "xiaohongshu.get.comments",
            "tools.upload.image",
            "toutiao.search.works",
        ):
            self.assertNotIn(cap_id, by_id(), cap_id)

    def test_describe_reports_async_false(self):
        result = describe(["douyin.get.daily.hot.rank", "no.such.capability"])
        self.assertEqual(["no.such.capability"], result["missing"])
        capability = result["capabilities"][0]
        self.assertEqual("douyin.get.daily.hot.rank", capability["id"])
        self.assertFalse(capability["async"])


class FindRankingTests(unittest.TestCase):
    def test_exact_name_phrase_ranks_first(self):
        result = find(query="小红书爆款笔记洞察")
        self.assertTrue(result["matches"])
        self.assertEqual("xiaohongshu.search.hot.notes", result["matches"][0]["id"])

    def test_platform_specific_query_finds_platform_capability(self):
        # 「榜单」归一成「榜」后完整命中「热门作品榜」，必须压过只沾「榜单」二字的候选。
        result = find(query="抖音作品榜单")
        self.assertTrue(result["matches"])
        self.assertEqual("douyin.get.daily.hot.rank", result["matches"][0]["id"])

    def test_rank_category_query_finds_rank_capability(self):
        # 「体育」不在任何能力文本里，matches 为空；nearest 按打分排序，
        # 榜单类能力必须排在最前面，让 agent 能从中挑出榜单能力。
        result = find(query="抖音体育榜单")
        self.assertEqual([], result["matches"])
        nearest_ids = [n["id"] for n in result["nearest"]]
        self.assertTrue(nearest_ids)
        self.assertTrue(all("rank" in cap_id for cap_id in nearest_ids[:2]), nearest_ids)
        self.assertIn("douyin.get.daily.hot.rank", nearest_ids)

    def test_distinctive_phrase_ranks_over_generic_words(self):
        # 「关键词」这类实词 + 整句命中能力名，必须压过只沾到「搜索」泛词的候选。
        result = find(query="快手关键词搜索账号")
        self.assertTrue(result["matches"])
        self.assertEqual("kuaishou.search.users", result["matches"][0]["id"])

    def test_generic_word_does_not_shadow_account_search(self):
        # 「搜索」是泛词，但「账号」实词要把搜索账号的能力排到详情类前面。
        result = find(query="抖音搜索账号")
        ids = [m["id"] for m in result["matches"]]
        self.assertTrue(ids)
        self.assertIn(result["matches"][0]["id"], {"douyin.search.users", "douyin.search.accounts.wide"})

    def test_platform_filter_returns_only_that_platform(self):
        result = find(query="搜索作品", platform="快手")
        self.assertTrue(result["matches"])
        self.assertEqual("kuaishou", result["matches"][0]["platform"])
        self.assertEqual("kuaishou.search.works", result["matches"][0]["id"])
        for match in result["matches"]:
            self.assertEqual("kuaishou", match["platform"])

    def test_disabled_platform_is_reported_as_unavailable(self):
        result = find(query="头条实时搜索")
        self.assertEqual([], result["matches"])
        self.assertEqual(["toutiao"], result["unavailable_platforms"])

    def test_ai_search_query_reports_unavailable(self):
        result = find(query="帮我做一次 AI 搜索")
        self.assertIn("ai_search", result["unavailable_platforms"])

    def test_unknown_platform_name(self):
        result = find(platform="微博")
        self.assertIn("error", result)

    def test_no_match_returns_empty_matches(self):
        result = find(query="量子纠缠视频去水印")
        self.assertEqual([], result["matches"])
        self.assertEqual([], result["nearest"])


class DispatchTests(unittest.TestCase):
    def test_prepare_adds_basic_source_and_defaults(self):
        item, payload = prepare("douyin.get.daily.hot.rank", {"type": "体育"})
        self.assertEqual("basic", payload["source"])
        self.assertIsInstance(item, dict)

    def test_prepare_rejects_filtered_capability(self):
        result = prepare("douyin.transcript", {"url": "https://example.com"})
        self.assertIn("error", result)

    def test_prepare_rejects_missing_required_and_unexpected(self):
        missing = prepare("douyin.search.articles", {})
        self.assertEqual("invalid_argument", missing["error"])
        self.assertIn("keyword", missing["missing"])
        unexpected = prepare("douyin.search.articles", {"keyword": "咖啡", "foo": 1})
        self.assertEqual("invalid_argument", unexpected["error"])
        self.assertEqual(["foo"], unexpected["unexpected"])

    def test_call_source_constant(self):
        self.assertEqual("basic", CALL_SOURCE)


if __name__ == "__main__":
    unittest.main()
