import unittest

from redfox_cloud_mcp.source import compose_source


class ComposeSourceTests(unittest.TestCase):
    def test_cloud_skill_suffix(self):
        self.assertEqual(compose_source("aliyunmarket", "cloud_skill"), "aliyunmarket-cloud_skill")

    def test_missing_keeps_channel(self):
        self.assertEqual(compose_source("aliyunmarket", None), "aliyunmarket")
        self.assertEqual(compose_source("aliyunmarket", "  "), "aliyunmarket")

    def test_already_prefixed_once(self):
        self.assertEqual(
            compose_source("aliyunmarket", "aliyunmarket-cloud_skill"),
            "aliyunmarket-cloud_skill",
        )

    def test_invalid_suffix_dropped(self):
        self.assertEqual(compose_source("aliyunmarket", "云技能"), "aliyunmarket")
        self.assertEqual(compose_source("aliyunmarket", "a b"), "aliyunmarket")


if __name__ == "__main__":
    unittest.main()
