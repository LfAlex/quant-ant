"""LLM 分析师提示词（票 64）：证据包分节呈现，每节都带 evidence id。"""

from __future__ import annotations

import json

from quant.llm.evidence import EvidencePack

SYSTEM_PROMPT = (
    "你是 A 股日终研究助理。只能使用用户提供的证据包（每条都带 evidence id）；"
    "每个结论必须在其 claims 中列出 evidence_ids；证据不足时降低 confidence 并在 missing "
    "中写明缺什么；禁止引用证据包之外的任何数据、常识或新闻；只输出一个 JSON 对象，"
    "不要输出解释性前缀、Markdown 代码块或后缀。"
)

SCHEMA_BLOCK = {
    "symbol": "600519.SH",
    "conclusion": "关注/观望/回避",
    "confidence": "high/medium/low",
    "trend": "多头/震荡/空头/未知",
    "levels": {"entry": 1520.0, "stop": 1444.0, "target": 1672.0},
    "risks": [
        {
            "text": "风险描述",
            "severity": "high/medium/low",
            "evidence_ids": ["ev:status:is_st"],
        }
    ],
    "catalysts": [{"text": "催化描述", "evidence_ids": ["ev:lhb:net"]}],
    "checklist": ["可执行检查项"],
    "thesis": "不超过 120 字的核心论据",
    "claims": [
        {"path": "trend", "value": "多头", "evidence_ids": ["ev:price:ma20", "ev:price:ma60"]},
        {"path": "levels.stop", "value": 1444.0, "evidence_ids": ["ev:price:low20"]},
    ],
    "missing": ["hit_summary"],
}


def build_user_prompt(pack: EvidencePack) -> str:
    card = pack.deterministic_card
    lines = [
        f"## 标的与日期\n{pack.symbol} @ {pack.trade_date.isoformat()}，"
        f"证据截止 {pack.cutoff}（只用此前的新闻/事件）。",
        "## 1 市场环境\n" + _market_section(pack),
        "## 2 个股行情与趋势\n"
        + _section(pack, "price")
        + "\n\n信号证据：\n"
        + _section(pack, "signal")
        + "\n\n状态与交易：\n"
        + _section(pack, "status"),
        "确定性基线（仅作对照，不是你的结论）："
        f"趋势={card.get('trend')}，收盘={card.get('close')}，"
        f"结论={card.get('conclusion')}，评分分位={card.get('score_percentile')}。",
        "## 3 因子与贡献\n" + _section(pack, "factor"),
        "## 4 公司事件\n" + _section(pack, "event"),
        "## 5 新闻/公告（PIT 过滤后）\n" + _section(pack, "news"),
        "## 6 历史胜率\n"
        + _section(pack, "hit")
        + "\n\n资金与情绪：\n"
        + _section(pack, "lhb")
        + "\n"
        + _section(pack, "limit"),
        "## 7 数据缺口与门禁\n" + _quality_section(pack),
        "## 8 输出 JSON schema\n"
        "严格按下面的结构输出 JSON。constraints：\n"
        "- conclusion 只能是 关注/观望/回避；confidence 只能是 high/medium/low；\n"
        "- trend 只能是 多头/震荡/空头/未知；\n"
        "- levels 中的数值必须 >0，缺失则用 null；\n"
        "- risks/catalysts 每条至少 1 个 evidence_ids；\n"
        "- claims 至少 1 条，每条至少 1 个 evidence_ids，path 用 trend/levels.entry/"
        "levels.stop/levels.target/conclusion 或 risks[i]/catalysts[i]；\n"
        "- thesis 不超过 120 字；missing 列出证据包里缺少的输入。\n"
        + json.dumps(SCHEMA_BLOCK, ensure_ascii=False, indent=2),
    ]
    return "\n\n".join(lines)


def _market_section(pack: EvidencePack) -> str:
    market = pack.market or {}
    breadth = market.get("breadth") or {}
    limits = market.get("limit_stats") or {}
    sentiment = market.get("sentiment") or {}
    if not (breadth or limits or sentiment):
        return "（未提供市场概览）"
    return (
        f"- 上涨 {breadth.get('up', '未提供')} 家，下跌 {breadth.get('down', '未提供')} 家，"
        f"上涨占比 {breadth.get('up_ratio', '未提供')}；\n"
        f"- 涨停 {limits.get('limit_up', '未提供')} 家，"
        f"炸板 {limits.get('limit_break', '未提供')} 家，"
        f"最高 {limits.get('max_boards', '未提供')} 板；\n"
        f"- 情绪阶段 {sentiment.get('stage', '未提供')}，"
        f"趋势 {sentiment.get('trend', '未提供')}。"
    )


def _section(pack: EvidencePack, kind: str) -> str:
    rows = [item for item in pack.items if item.kind == kind]
    if not rows:
        return "（无）"
    return "\n".join(f"- [{item.id}] {item.display}" for item in rows)


def _quality_section(pack: EvidencePack) -> str:
    gates = pack.data_quality.get("gates") or []
    gate_lines = [f"- {gate.get('name')}: {gate.get('status')}" for gate in gates]
    if not gate_lines:
        gate_lines = ["- （无门禁）"]
    missing = pack.missing or []
    missing_line = f"- missing: {', '.join(missing)}" if missing else "- missing: （无）"
    return missing_line + "\n" + "\n".join(gate_lines)
