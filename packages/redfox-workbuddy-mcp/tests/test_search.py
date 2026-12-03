import unittest

from redfox_workbuddy_mcp.dispatch import prepare
from redfox_workbuddy_mcp.search import describe, find


class SchemaTests(unittest.TestCase):
    def test_instructions_name_platforms_and_rank_category(self):
        from redfox_workbuddy_mcp.schema import capability_ids, instructions, param_specs

        text = instructions()
        self.assertTrue(text.startswith("红狐数据(RedFox)提供抖音、小红书、快手、微信公众号、微信视频号、B站、头条、TikTok、Instagram、X（推特）、YouTube、懂车帝、汽车之家、易车等平台的公开数据，以及 AI 搜索、图片与视频生成、下载上传等创作能力。"))
        self.assertIn("douyin.get.daily.hot.rank", text)
        self.assertIn("抖音：", text)
        self.assertIn("体育", text)
        self.assertIn("小红书：", text)
        self.assertIn("小红书", text)
        described = {item["name"]: item["description"] for item in param_specs()}
        self.assertTrue(described["type"].startswith("榜单或推荐的分类"))
        self.assertIn("体育", described["type"])
        self.assertIn("keyword", described)
        self.assertNotIn("ai_gen", text)
        self.assertNotIn("ai_search", text)
        self.assertIn("AI 搜索", text)
        self.assertIn("下载与上传", text)
        self.assertIn("上传", text)
        self.assertIn("https://redfox.hk?source=workbuddy", text)
        self.assertIn("红狐数据工具暂无当前数据", text)
        self.assertIn("抖音：", text)
        self.assertIn("快手：", text)
        self.assertIn("TikTok：", text)
        from redfox_workbuddy_mcp.schema import find_param_descriptions

        fields = find_param_descriptions()
        self.assertIn("抖音体育榜单", fields["query"])
        self.assertIn("douyin（抖音）", fields["platform"])
        self.assertIn("下载与上传", fields["platform"])
        self.assertIn("AI 生成", fields["platform"])
        self.assertIn("小红书", fields["platform"])
        self.assertIn("social", fields["category"])
        self.assertIn("auto", fields["category"])
        self.assertIn("ai", fields["category"])
        self.assertIn("tools", fields["category"])
        for name, desc in described.items():
            self.assertFalse(desc.startswith("参数 "), name)


class AllPlatformsOpenTests(unittest.TestCase):
    def test_tools_ai_search_and_ai_gen_are_in_the_catalog(self):
        from redfox_workbuddy_mcp.search import load_catalog

        ids = [item["id"] for item in load_catalog()]
        self.assertEqual(len(ids), 118)
        self.assertTrue(any(item.startswith("tools.") for item in ids))
        self.assertTrue(any(item.startswith("ai_gen.") for item in ids))
        self.assertTrue(any(item.startswith("ai_search.") for item in ids))
        described = describe([
            "tools.download",
            "ai_gen.gpt.image.generate",
            "ai_search.kimi",
            "douyin.get.daily.hot.rank",
        ])
        self.assertEqual(described["missing"], [])
        self.assertEqual(len(described["capabilities"]), 4)
        looked = find("下载图片")
        self.assertTrue(any(item["id"].startswith("tools.") for item in looked["matches"] + looked["nearest"]))
        prepared = prepare("tools.upload.image", {"file": "a.png", "format": "png"})
        self.assertIsInstance(prepared, tuple)
        self.assertEqual(prepared[1]["source"], "workbuddy")

    def test_find_and_describe_support_ai_categories(self):
        kimi = find("kimi 联网搜索")
        self.assertIn("ai_search.kimi", [item["id"] for item in kimi["matches"] + kimi["nearest"]])
        by_category = find("kimi", category="ai")
        self.assertTrue(by_category["matches"])
        self.assertTrue(all(item["category"] == "ai" for item in by_category["matches"]))
        tools = find("下载图片")
        self.assertTrue(any(item["id"].startswith("tools.") for item in tools["matches"] + tools["nearest"]))

    def test_xiaohongshu_is_available(self):
        xhs = find("小红书笔记")
        self.assertTrue(any(item["id"].startswith("xiaohongshu.") for item in xhs["matches"] + xhs["nearest"]))
        described = describe(["xiaohongshu.search.articles"])
        self.assertEqual(described["missing"], [])
        self.assertTrue(described["capabilities"][0]["params"])
        prepared = prepare("xiaohongshu.search.articles", {"keyword": "露营"})
        self.assertEqual(prepared[1]["source"], "workbuddy")


class FindTests(unittest.TestCase):
    def test_douyin_hot_is_lexical(self):
        result = find("抖音热门作品")
        self.assertNotIn("error", result)
        ids = [item["id"] for item in result["matches"]]
        self.assertTrue(ids)
        self.assertLessEqual(len(ids), 6)
        self.assertTrue(all(item.startswith("douyin.") for item in ids))
        self.assertIn("douyin", result["platforms"])

    def test_platform_only_lists_nearest_without_matches(self):
        result = find(platform="抖音")
        self.assertEqual(result["matches"], [])
        self.assertGreaterEqual(len(result["nearest"]), 10)
        self.assertTrue(all(item["id"].startswith("douyin.") for item in result["nearest"]))

    def test_unknown_need_does_not_substitute(self):
        result = find("抖音天气预报")
        self.assertEqual(result["matches"], [])
        self.assertTrue(result["unknown"])
        self.assertTrue(result["nearest"])

    def test_kimi_search_is_open(self):
        result = find("kimi 联网搜索")
        ids = [item["id"] for item in result["matches"]]
        self.assertIn("ai_search.kimi", ids)

    def test_broad_query_caps_at_six(self):
        result = find("搜索")
        self.assertLessEqual(len(result["matches"]), 6)

    def test_describe_and_prepare_reject_before_call(self):
        described = describe(["douyin.search.articles"])
        self.assertEqual(described["missing"], [])
        self.assertTrue(described["capabilities"][0]["params"])
        rejected = prepare("douyin.search.articles", {})
        self.assertIsInstance(rejected, dict)
        self.assertEqual(rejected["error"], "invalid_argument")
        missing_cap = prepare("douyin.private.messages", {"keyword": "x"})
        self.assertEqual(missing_cap["error"], "invalid_argument")

    def test_prepare_uses_workbuddy_source(self):
        from redfox_workbuddy_mcp.dispatch import CALL_SOURCE

        item, payload, _timeout = prepare("douyin.get.daily.hot.rank", {"type": "体育"})
        self.assertEqual(item["id"], "douyin.get.daily.hot.rank")
        self.assertEqual(payload["source"], CALL_SOURCE)
        self.assertEqual(payload["source"], "workbuddy")
        self.assertEqual(payload["type"], "体育")


class ConsentUrlTests(unittest.TestCase):
    def test_consent_redirect_adds_source_and_txn(self):
        from redfox_workbuddy_mcp.oauth import CONSENT_SOURCE, _with_txn
        from urllib.parse import parse_qs, urlsplit

        url = _with_txn("https://redfox.hk/oauth/consent", "txn-abc")
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["source"], [CONSENT_SOURCE])
        self.assertEqual(query["txn_id"], ["txn-abc"])
        kept = _with_txn("https://redfox.hk/oauth/consent?source=keep-me", "txn-2")
        kept_query = parse_qs(urlsplit(kept).query)
        self.assertEqual(kept_query["source"], ["keep-me"])
        self.assertEqual(kept_query["txn_id"], ["txn-2"])


if __name__ == "__main__":
    unittest.main()
