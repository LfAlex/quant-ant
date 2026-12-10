"""热门帖子装饰层：热度、标签与提及个股的纯函数口径。"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from quant.data.social.hot import (
    extract_mentions,
    normalize_stock_name,
    post_heat,
    post_tags,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
STOCKS = {
    "603960.SH": "克来机电",
    "688827.SH": "钶锐锶",
    "000001.SZ": "平安银行",
    "301718.SZ": "N通则康威",
}


def test_post_heat_matches_sql_order() -> None:
    post = {"view_count": 100, "reply_count": 10, "useful_count": 5}
    assert post_heat(post) == 140
    assert post_heat({"view_count": None}) == 0


def test_post_tags_review_keyword_and_intraday_window() -> None:
    review = {
        "title": "复盘：机器人方向",
        "body": "",
        "published_at": datetime(2026, 11, 26, 20, tzinfo=SHANGHAI).isoformat(),
    }
    assert post_tags(review) == ["复盘"]

    intraday = {
        "title": "盘面观察",
        "body": "",
        "published_at": datetime(2026, 11, 26, 10, tzinfo=SHANGHAI).isoformat(),
    }
    assert post_tags(intraday) == ["实盘讨论"]

    weekend = {
        "title": "周末闲聊",
        "body": "",
        "published_at": datetime(2026, 11, 28, 10, tzinfo=SHANGHAI).isoformat(),
    }
    assert post_tags(weekend) == []


def test_extract_mentions_prefers_codes_and_named_tags() -> None:
    text = "关注 $钶锐锶(688827)$，再看看 603960.SH，20261110 这天不算代码"
    mentions = extract_mentions(text, STOCKS)
    assert [item["symbol"] for item in mentions] == ["688827.SH", "603960.SH"]


def test_extract_mentions_falls_back_to_normalized_names() -> None:
    text = "克来机电和通则康威都值得看"
    mentions = extract_mentions(text, STOCKS)
    symbols = [item["symbol"] for item in mentions]
    assert symbols == ["603960.SH", "301718.SZ"]
    assert mentions[1]["name"] == "N通则康威"


def test_normalize_stock_name_strips_listing_marks() -> None:
    assert normalize_stock_name("N通则康威") == "通则康威"
    assert normalize_stock_name("粤芯半导体-U") == "粤芯半导体"
    assert normalize_stock_name("*ST海航") == "海航"
