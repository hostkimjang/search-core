import unittest
from importlib.util import find_spec
from types import SimpleNamespace


@unittest.skipUnless(find_spec("searx"), "requires the pinned SearXNG runtime")
class NaverWebDocumentParserTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from searx.engines import naver

        cls.naver = naver

    def test_title_link_takes_precedence_over_site_profile(self):
        response = SimpleNamespace(text="""
            <div class="fds-web-normal-doc-root">
              <a href="https://example.org/">사이트 프로필</a>
              <a href="https://example.org/novel/123">
                <span class="sds-comps-text-type-headline1">테스트 소설</span>
              </a>
              <span class="sds-comps-text-type-body1">작품 소개</span>
            </div>
        """)

        [result] = self.naver.response(response)

        self.assertEqual("https://example.org/novel/123", result.url)
        self.assertEqual("테스트 소설", result.title)
        self.assertEqual("작품 소개", result.content)

    def test_fallback_link_skips_naver_keep(self):
        response = SimpleNamespace(text="""
            <div class="fds-web-normal-doc-root">
              <a href="https://keep.naver.com/entry/123">
                <span class="sds-comps-text-type-headline1">테스트 소설</span>
              </a>
              <a href="https://example.org/novel/123">작품 링크</a>
            </div>
        """)

        [result] = self.naver.response(response)

        self.assertEqual("https://example.org/novel/123", result.url)

    def test_incomplete_document_card_produces_no_result(self):
        response = SimpleNamespace(text="""
            <div class="fds-web-normal-doc-root">
              <span class="sds-comps-text-type-headline1">링크 없는 소설</span>
            </div>
        """)

        self.assertEqual([], self.naver.response(response))


if __name__ == "__main__":
    unittest.main()
