from datetime import date

from quant.data.bazi import bazi_wuxing, compute_bazi


def test_compute_bazi_known_stock():
    values = compute_bazi(date(2001, 8, 27))  # 600519.SH 贵州茅台上市日
    assert values["lunar_date"] == "二〇〇一年七月初九"
    assert values["text"] == "辛巳 丙申 壬戌 乙巳"
    assert values["year"] == "辛巳"
    assert values["month"] == "丙申"
    assert values["day"] == "壬戌"
    assert values["hour"] == "乙巳"
    assert (values["lunar_year"], values["lunar_month"], values["lunar_day"]) == (2001, 7, 9)


def test_compute_bazi_is_deterministic_and_serializable():
    first = compute_bazi(date(1991, 4, 3))
    second = compute_bazi(date(1991, 4, 3))
    assert first == second
    assert first["text"] == " ".join(first[key] for key in ("year", "month", "day", "hour"))
    assert first["hour"] == "丁巳"  # 09:00 落入巳时


def test_bazi_wuxing_counts_pillars():
    counts = bazi_wuxing(compute_bazi(date(2001, 8, 27)))
    assert set(counts) == {"木", "火", "土", "金", "水"}
    assert sum(counts.values()) == 8
    # 辛巳 丙申 壬戌 乙巳：金火 火金 水土 木火
    assert counts == {"木": 1, "火": 3, "土": 1, "金": 2, "水": 1}
