# SPDX-License-Identifier: AGPL-3.0-or-later
# 출처: SearXNG searx/engines/naver.py, 2026.11.17-cf3c20177 이미지. 원본 라이선스(AGPL-3.0-or-later)를 유지한다.
# 업스트림 SHA256: cd9c949783c6e8ccf4c1ebfb78eb15fe9d779a5e1718d9cbe5ba4bde77345f89
# 변경: parse_general이 카드의 첫 http 링크 대신 제목 span을 감싼 링크를 결과 URL로 쓴다(_general_title_url).
# 업스트림 naver.py가 위 SHA256과 달라지면 tools/search_core.py upgrade 보고서가 알린다.
# pylint: disable=line-too-long
"""Naver for SearXNG"""

import typing as t

from urllib.parse import urlencode
from lxml import html

from searx.exceptions import SearxEngineAPIException, SearxEngineXPathException
from searx.result_types import EngineResults, MainResult
from searx.utils import (
    eval_xpath_getindex,
    eval_xpath_list,
    eval_xpath,
    extract_text,
    extr,
    html_to_text,
    parse_duration_string,
    js_obj_str_to_python,
)

# engine metadata
about = {
    "website": "https://search.naver.com",
    "wikidata_id": "Q485639",
    "use_official_api": False,
    "require_api_key": False,
    "results": "HTML",
}
language = "ko"

categories = []
paging = True

time_range_support = True
time_range_dict = {"day": "1d", "week": "1w", "month": "1m", "year": "1y"}

base_url = "https://search.naver.com"

naver_category = "general"
"""Naver supports general, images, news, videos search.

- ``general``: search for general
- ``images``: search for images
- ``news``: search for news
- ``videos``: search for videos
"""

# Naver cannot set the number of results on one page, set default value for paging
naver_category_dict = {
    "general": {
        "start": 15,
        "where": "web",
    },
    "images": {
        "start": 50,
        "where": "image",
    },
    "news": {
        "start": 10,
        "where": "news",
    },
    "videos": {
        "start": 48,
        "where": "video",
    },
}


def setup(_: dict[str, t.Any]) -> bool | None:
    if naver_category not in ('general', 'images', 'news', 'videos'):
        raise SearxEngineAPIException(f"Unsupported category: {naver_category}")


def request(query, params):
    query_params = {
        "query": query,
    }

    if naver_category in naver_category_dict:
        query_params["start"] = (params["pageno"] - 1) * naver_category_dict[naver_category]["start"] + 1
        query_params["where"] = naver_category_dict[naver_category]["where"]

    if params["time_range"] in time_range_dict:
        query_params["nso"] = f"p:{time_range_dict[params['time_range']]}"

    params["url"] = f"{base_url}/search.naver?{urlencode(query_params)}"
    return params


def response(resp) -> EngineResults:
    parsers = {'general': parse_general, 'images': parse_images, 'news': parse_news, 'videos': parse_videos}

    return parsers[naver_category](resp.text)


def _general_title_url(item, title_nodes):
    """제목 span을 감싼 링크를 결과 URL로 쓴다.

    카드 앞부분의 http 링크는 사이트 프로필(예: https://novelpia.com/)이다. 업스트림처럼 첫 링크를 쓰면
    상세 URL 대신 사이트 첫 페이지가 들어가고, 같은 사이트 결과가 URL 하나로 합쳐진다.
    제목 링크를 찾지 못할 때만 업스트림과 같은 방식으로 첫 http 링크를 쓴다.
    """
    for node in title_nodes or []:
        for anchor in node.iterancestors("a"):
            href = (anchor.get("href") or "").strip()
            if href.startswith("http") and "keep.naver.com" not in href:
                return href
            break
    try:
        return eval_xpath_getindex(
            item, ".//a[starts-with(@href, 'http') and not(contains(@href, 'keep.naver.com'))]/@href", 0
        )
    except (ValueError, TypeError, SearxEngineXPathException):
        return None


def parse_general(data):
    results = EngineResults()

    dom = html.fromstring(data)

    for item in eval_xpath_list(dom, "//div[contains(@class, 'fds-web-normal-doc-root')]"):
        thumbnail = extract_text(
            eval_xpath(
                item,
                ".//div[contains(@class, 'sds-comps-image') and not(contains(@class, 'sds-comps-image-circle'))]/img/@src",
            )
        )

        title_nodes = eval_xpath(item, ".//span[contains(@class, 'sds-comps-text-type-headline1')]")
        title = extract_text(title_nodes)

        url = _general_title_url(item, title_nodes)

        content = extract_text(eval_xpath(item, ".//span[contains(@class, 'sds-comps-text-type-body1')]"))

        if title and url:
            results.add(
                MainResult(
                    title=title,
                    url=url,
                    content=content or "",
                    thumbnail=thumbnail or "",
                )
            )

    return results


def parse_images(data):
    results = []

    match = extr(data, 'var imageSearchTabData =', '</script>')
    if match:
        json = js_obj_str_to_python(match.strip().rstrip(';'))
        items = json.get('content', {}).get('items', [])

        for item in items:
            results.append(
                {
                    "template": "images.html",
                    "url": item.get('link'),
                    "thumbnail_src": item.get('thumb'),
                    "img_src": item.get('originalUrl'),
                    "title": html_to_text(item.get('title')),
                    "source": item.get('source'),
                    "resolution": f"{item.get('orgWidth')} x {item.get('orgHeight')}",
                }
            )

    return results


def parse_news(data):
    results = EngineResults()
    dom = html.fromstring(data)

    for item in eval_xpath_list(
        dom, "//div[contains(@class, 'sds-comps-base-layout') and contains(@class, 'sds-comps-full-layout')]"
    ):
        title = extract_text(eval_xpath(item, ".//span[contains(@class, 'sds-comps-text-type-headline1')]/text()"))

        url = eval_xpath_getindex(item, ".//a[@href and @nocr='1']/@href", 0)

        content = extract_text(eval_xpath(item, ".//span[contains(@class, 'sds-comps-text-type-body1')]"))

        thumbnail = None
        try:
            thumbnail = eval_xpath_getindex(
                item,
                ".//div[contains(@class, 'sds-comps-image') and contains(@class, 'sds-rego-thumb-overlay')]//img[@src]/@src",
                0,
            )
        except (ValueError, TypeError, SearxEngineXPathException):
            pass

        if title and content and url:
            results.add(
                MainResult(
                    title=title,
                    url=url,
                    content=content,
                    thumbnail=thumbnail or "",
                )
            )

    return results


def parse_videos(data):
    res = EngineResults()

    dom = html.fromstring(data)

    for item in eval_xpath_list(dom, "//li[contains(@class, 'video_item')]"):
        url = eval_xpath_getindex(item, ".//a[contains(@class, 'info_title')]/@href", 0)

        thumbnail = ""
        try:
            thumbnail = eval_xpath_getindex(item, ".//img[contains(@class, 'thumb')]/@src", 0)
        except (ValueError, TypeError, SearxEngineXPathException):
            pass

        length = None
        try:
            length = parse_duration_string(extract_text(eval_xpath(item, ".//span[contains(@class, 'time')]")) or "")
        except (ValueError, TypeError):
            pass

        res.add(
            res.types.Video(
                title=extract_text(eval_xpath(item, ".//a[contains(@class, 'info_title')]")) or "",
                url=url,
                thumbnail=thumbnail,
                length=length,
            )
        )

    return res
