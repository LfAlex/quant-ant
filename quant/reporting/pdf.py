"""周报/月报 PDF 渲染（reportlab，无系统依赖）。

字体策略：优先注册系统中文 TTF；缺失时回退 reportlab 内置 CID 字体并告警，
保证不输出乱码（票 39 验收）。
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from quant.core.logger import logger

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "C:/Windows/Fonts/msyh.ttc",
)
CID_FALLBACK = "STSong-Light"
_FONT: str | None = None

NA = "暂无"


def _register_font() -> str:
    global _FONT
    if _FONT is not None:
        return _FONT
    for path in FONT_CANDIDATES:
        if not Path(path).exists():
            continue
        try:
            pdfmetrics.registerFont(TTFont("ReportCJK", path, subfontIndex=0))
            _FONT = "ReportCJK"
            return _FONT
        except Exception as exc:  # noqa: BLE001 - 字体文件损坏时继续尝试
            logger.warning("注册中文字体失败 {}：{}", path, exc)
    logger.warning("未找到中文字体，回退内置 {}，个别阅读器可能缺字", CID_FALLBACK)
    pdfmetrics.registerFont(UnicodeCIDFont(CID_FALLBACK))
    _FONT = CID_FALLBACK
    return _FONT


def _styles(font: str) -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "ReportTitle",
            parent=base["Title"],
            fontName=font,
            fontSize=20,
            leading=26,
            alignment=TA_CENTER,
            spaceAfter=4,
        ),
        "subtitle": ParagraphStyle(
            "ReportSubtitle",
            parent=base["Normal"],
            fontName=font,
            fontSize=9,
            leading=13,
            alignment=TA_CENTER,
            textColor=colors.HexColor("#666666"),
        ),
        "heading": ParagraphStyle(
            "ReportHeading",
            parent=base["Heading2"],
            fontName=font,
            fontSize=13,
            leading=18,
            spaceBefore=12,
            spaceAfter=6,
            textColor=colors.HexColor("#1f3d7a"),
        ),
        "body": ParagraphStyle(
            "ReportBody",
            parent=base["Normal"],
            fontName=font,
            fontSize=9.5,
            leading=15,
        ),
        "small": ParagraphStyle(
            "ReportSmall",
            parent=base["Normal"],
            fontName=font,
            fontSize=8,
            leading=11,
            textColor=colors.HexColor("#777777"),
        ),
        "cell": ParagraphStyle(
            "ReportCell",
            parent=base["Normal"],
            fontName=font,
            fontSize=8.5,
            leading=11,
        ),
    }


def _num(value: Any, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return NA
    try:
        number = float(value)
    except (TypeError, ValueError):
        return NA
    return f"{number:,.{digits}f}{suffix}"


def _pct(value: Any, digits: int = 2) -> str:
    if value is None:
        return NA
    try:
        number = float(value)
    except (TypeError, ValueError):
        return NA
    return f"{number * 100:.{digits}f}%"


def _money(value: Any) -> str:
    if value is None:
        return NA
    try:
        number = float(value)
    except (TypeError, ValueError):
        return NA
    if abs(number) >= 1e12:
        return f"{number / 1e12:.2f} 万亿"
    return f"{number / 1e8:.2f} 亿"


def _table(
    header: list[str],
    rows: list[list[str]],
    styles: dict[str, ParagraphStyle],
    widths: list[float] | None = None,
) -> Table:
    data = [[Paragraph(cell, styles["cell"]) for cell in header]]
    data += [[Paragraph(cell, styles["cell"]) for cell in row] for row in rows]
    table = Table(data, colWidths=widths, repeatRows=1, hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8eefb")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#1f3d7a")),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c9d3e6")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#fafbfe")]),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    return table


def _market_section(report: dict[str, Any], styles: dict[str, ParagraphStyle]) -> list[Any]:
    market = report.get("market") or {}
    breadth = market.get("breadth") or {}
    sentiment = market.get("sentiment") or {}
    limit_stats = market.get("limit_stats") or {}
    indexes = market.get("indexes") or []

    story: list[Any] = [Paragraph("一、市场回顾", styles["heading"])]
    lines = [
        f"涨跌家数：上涨 {_num(breadth.get('up'), 0)} 家 / "
        f"下跌 {_num(breadth.get('down'), 0)} 家 / "
        f"平盘 {_num(breadth.get('flat'), 0)} 家，上涨占比 {_pct(breadth.get('up_ratio'))}。",
        f"涨停 {_num(limit_stats.get('limit_up'), 0)} 家 / "
        f"炸板 {_num(limit_stats.get('limit_break'), 0)} 家 / "
        f"最高 {_num(limit_stats.get('max_boards'), 0)} 板。",
        f"情绪温度 {_num(sentiment.get('thermometer'), 1)}，"
        f"阶段「{sentiment.get('stage') or NA}」，"
        f"趋势「{sentiment.get('trend') or NA}」。",
    ]
    if indexes:
        index = indexes[0]
        lines.insert(
            0,
            f"{index.get('name') or '指数'} 收 {_num(index.get('close'))}，"
            f"当日 {_num(index.get('pct_change'), 2, '%')}。",
        )
    story.extend(Paragraph(line, styles["body"]) for line in lines)

    curve = market.get("curve") or []
    if curve:
        story.append(Spacer(1, 4))
        story.append(
            _table(
                ["交易日", "涨停", "炸板", "最高板"],
                [
                    [
                        str(row.get("trade_date") or NA),
                        _num(row.get("limit_up"), 0),
                        _num(row.get("limit_break"), 0),
                        _num(row.get("max_boards"), 0),
                    ]
                    for row in curve[-5:]
                ],
                styles,
            )
        )
    return story


def _strategy_section(report: dict[str, Any], styles: dict[str, ParagraphStyle]) -> list[Any]:
    story: list[Any] = [Paragraph("二、策略表现", styles["heading"])]
    rows = []
    for item in report.get("strategies") or []:
        metrics = item.get("metrics") or {}
        rows.append(
            [
                str(item.get("name") or NA),
                f"v{item.get('version')}",
                _pct(metrics.get("annualized_return")),
                _num(metrics.get("sharpe_ratio")),
                _pct(metrics.get("max_drawdown")),
                _num(metrics.get("turnover"), 3),
                str(item.get("origin_badge") or NA),
            ]
        )
    story.append(
        _table(
            ["策略", "版本", "年化收益", "夏普", "最大回撤", "换手", "来源"],
            rows or [[NA, NA, NA, NA, NA, NA, NA]],
            styles,
        )
    )
    if not rows:
        story.append(Paragraph("本地暂无已完成回测的策略，指标显示为「暂无」。", styles["small"]))
    return story


def _changes_section(report: dict[str, Any], styles: dict[str, ParagraphStyle]) -> list[Any]:
    story: list[Any] = [Paragraph("三、持仓变动（信号口径）", styles["heading"])]
    rows = []
    for item in report.get("changes") or []:
        added = item.get("added") or []
        removed = item.get("removed") or []
        rows.append(
            [
                f"{item.get('name') or NA} v{item.get('version')}",
                str(item.get("latest_date") or NA),
                _num(item.get("signal_count"), 0),
                f"{len(added)}（{', '.join(added[:4]) or NA}）",
                f"{len(removed)}（{', '.join(removed[:4]) or NA}）",
            ]
        )
    story.append(
        _table(
            ["策略", "最新信号日", "信号数", "新增", "移出"],
            rows or [[NA, NA, NA, NA, NA]],
            styles,
            widths=[90, 62, 42, 150, 150],
        )
    )
    if not rows:
        story.append(Paragraph("报告期内没有已发布的策略信号。", styles["small"]))
    return story


def _factor_section(report: dict[str, Any], styles: dict[str, ParagraphStyle]) -> list[Any]:
    story: list[Any] = [Paragraph("四、因子排名（最近月度 RankIC）", styles["heading"])]
    rows = [
        [
            str(item.get("factor_name") or NA),
            str(item.get("month") or NA),
            _num(item.get("rank_ic"), 4),
            _num(item.get("ir")),
            str(item.get("origin_badge") or NA),
        ]
        for item in report.get("factors") or []
    ]
    story.append(
        _table(
            ["因子", "月份", "RankIC", "IR", "来源"],
            rows or [[NA, NA, NA, NA, NA]],
            styles,
        )
    )
    if not rows:
        story.append(Paragraph("尚未运行因子生命周期月度任务，因子排名暂无。", styles["small"]))
    return story


def _risk_section(report: dict[str, Any], styles: dict[str, ParagraphStyle]) -> list[Any]:
    story: list[Any] = [Paragraph("五、风险指标", styles["heading"])]
    rows = []
    for item in report.get("strategies") or []:
        metrics = item.get("metrics") or {}
        rows.append(
            [
                str(item.get("name") or NA),
                _pct(metrics.get("volatility")),
                _pct(metrics.get("max_drawdown")),
                _num(metrics.get("information_ratio")),
                _pct(metrics.get("win_rate")),
            ]
        )
    story.append(
        _table(
            ["策略", "年化波动", "最大回撤", "信息比率", "胜率"],
            rows or [[NA, NA, NA, NA, NA]],
            styles,
        )
    )
    return story


def render_report_pdf(report: dict[str, Any]) -> bytes:
    if not isinstance(report, dict) or "kind" not in report:
        raise ValueError("报表数据结构不完整")
    font = _register_font()
    styles = _styles(font)
    buffer = io.BytesIO()
    period = report.get("period") or {}
    label = report.get("label") or "报告"
    title = f"quant-ant {label}"
    subtitle = (
        f"报告期 {period.get('start') or NA} ~ {period.get('end') or NA}　|　"
        f"数据快照日 {report.get('data_snapshot_date') or NA}"
    )
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=title,
        author="quant-ant",
    )
    story: list[Any] = [
        Paragraph(title, styles["title"]),
        Paragraph(subtitle, styles["subtitle"]),
        Spacer(1, 6),
    ]
    story.extend(_market_section(report, styles))
    story.extend(_strategy_section(report, styles))
    story.extend(_changes_section(report, styles))
    story.extend(_factor_section(report, styles))
    story.extend(_risk_section(report, styles))
    story.append(Spacer(1, 10))
    story.append(Paragraph(report.get("disclaimer") or NA, styles["small"]))

    def _footer(canvas: Any, doc_obj: Any) -> None:
        canvas.saveState()
        canvas.setFont(font, 8)
        canvas.setFillColor(colors.HexColor("#888888"))
        canvas.drawString(15 * mm, 8 * mm, f"quant-ant · {label} · {period.get('end') or NA}")
        canvas.drawRightString(A4[0] - 15 * mm, 8 * mm, f"第 {doc_obj.page} 页")
        canvas.restoreState()

    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buffer.getvalue()
