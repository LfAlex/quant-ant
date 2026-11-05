"""AkShare 主源适配器。

已实现：交易日历、股票列表（含板块/上市日期）、不复权日线。
待后续票交付：除权除息事件（票 05）、财务三大报表（票 07）。

口径注意：stock_zh_a_daily 的成交量单位为「股」，需÷100 转为「手」；turnover 为「小数」
换手率（0.0096 = 0.96%），与 baostock 的百分比口径换算后同列入库（票 56）——
与详细设计 §5.1 一致，全系统唯一入库口径：只存不复权价。
"""

from __future__ import annotations

from datetime import date

import akshare as ak
import pandas as pd

from quant.core.logger import logger
from quant.data.ingestion.base import (
    BalanceSheet,
    FinancialReport,
    RateLimiter,
    call_with_backoff,
    check_turnover_fraction,
)
from quant.data.ingestion.events_parse import parse_akshare_events
from quant.data.ingestion.financial_parse import (
    parse_akshare_financials,
    parse_cn_date,
    parse_cn_number,
)
from quant.data.ingestion.fund_flow_parse import (
    parse_fund_flow_history,
    parse_fund_flow_rank,
)

_DAILY_COLUMNS = {
    "date": "date",
    "open": "open",
    "high": "high",
    "low": "low",
    "close": "close",
    "volume": "volume",  # 原始单位：股，需÷100 转手
    "amount": "amount",
    "turnover": "turnover_rate",
}

# 东财「资产负债表-按报告期」：总资产列=资产总计，总负债列=负债合计（不是流动负债）
BALANCE_COLUMNS = ("股票代码", "资产-总资产", "负债-总负债", "公告日期")


def _to_akshare_symbol(symbol: str) -> str:
    """统一 symbol → akshare stock_zh_a_daily 格式（sh600519 / sz000001）。"""
    code, exchange = symbol.split(".")
    return f"{exchange.lower()}{code}"


def to_symbol(code: str) -> str:
    """裸代码 → 统一 symbol（600000.SH / 000001.SZ / 430047.BJ）。"""
    if "." in code:
        return code
    if code.startswith(("60", "68")):
        return f"{code}.SH"
    if code.startswith(("00", "30")):
        return f"{code}.SZ"
    if code.startswith(("43", "83", "87", "92")):
        return f"{code}.BJ"
    raise ValueError(f"无法识别的股票代码: {code!r}")


def _from_sina_symbol(value: str) -> str:
    """新浪代码（sh600000 / sz000001）→ 统一 symbol。"""
    text = str(value).strip()
    prefix = text[:2].lower()
    if prefix in {"sh", "sz", "bj"}:
        return to_symbol(text[2:])
    return to_symbol(text)


def parse_akshare_balance_sheet(
    df: pd.DataFrame,
    report_period: str,
    *,
    source: str = "akshare_zcfz_em",
) -> list[BalanceSheet]:
    """东财「资产负债表-按报告期」全市场行 → 资产总计 / 负债合计。

    口径：`资产-总资产`=资产总计，`负债-总负债`=负债合计（不是流动负债）。
    只跳过源自己给出无效值的行（缺值 / 非正总资产 / 负负债 / 代码不认识），
    不补 0、不外推；调用方用 `len(df)` 与返回行数之差判断是否异常。
    """
    if df is None or df.empty:
        return []
    missing = [name for name in BALANCE_COLUMNS if name not in df.columns]
    if missing:
        raise ValueError(f"stock_zcfz_em 缺失字段 {missing}（接口变更？）")
    rows: list[BalanceSheet] = []
    for record in df.to_dict("records"):
        assets = parse_cn_number(record.get("资产-总资产"))
        liab = parse_cn_number(record.get("负债-总负债"))
        if assets is None or liab is None or assets <= 0 or liab < 0:
            continue
        code = str(record.get("股票代码") or "").strip()
        try:
            symbol = to_symbol(code.zfill(6))
        except ValueError:
            continue
        rows.append(
            BalanceSheet(
                symbol=symbol,
                report_period=report_period,
                total_assets=assets,
                total_liab=liab,
                announce_date=parse_cn_date(record.get("公告日期")),
                source=source,
            )
        )
    return rows


def classify(code: str) -> tuple[str, str]:
    """裸代码 → (交易所, 板块)。"""
    if code.startswith(("60",)):
        return ("SH", "主板")
    if code.startswith(("68",)):
        return ("SH", "科创板")
    if code.startswith(("00",)):
        return ("SZ", "主板")
    if code.startswith(("30",)):
        return ("SZ", "创业板")
    if code.startswith(("43", "83", "87", "92")):
        return ("BJ", "北交所")
    raise ValueError(f"无法识别的股票代码: {code!r}")


def _normalize_daily(df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """标准化日线数据：列重命名、volume 转手、计算衍生字段。"""
    out = df.rename(columns=_DAILY_COLUMNS)
    missing = set(_DAILY_COLUMNS) - set(df.columns)
    if missing:
        raise ValueError(f"stock_zh_a_daily 缺失关键字段 {sorted(missing)}（接口变更？）")
    out = out[list(_DAILY_COLUMNS.values())]
    out["date"] = pd.to_datetime(out["date"]).dt.date  # type: ignore[union-attr]
    out["volume"] = (out["volume"] / 100).round(0).astype(int)  # 股→手
    # 新浪 turnover 本来就是小数（0.0096 = 0.96%），这里只守口径，不换算（票 56）
    out["turnover_rate"] = check_turnover_fraction(
        out["turnover_rate"], source="akshare", symbol=symbol
    )
    # 计算衍生字段
    prev_close = out["close"].shift(1)  # type: ignore[union-attr]
    out["amplitude"] = ((out["high"] - out["low"]) / prev_close * 100).round(2)
    out["pct_change"] = ((out["close"] - prev_close) / prev_close * 100).round(2)
    out["change"] = (out["close"] - prev_close).round(2)
    # 首日无前收，填 0
    out.loc[out.index[0], ["amplitude", "pct_change", "change"]] = 0.0
    return out.sort_values(by="date").reset_index(drop=True)  # type: ignore[arg-type]


class AkShareAdapter:
    """AkShare 主源：单连接限流 + 指数退避重试。"""

    def __init__(self, min_interval: float = 0.5) -> None:
        self._limiter = RateLimiter(min_interval)

    def _call(self, fn, **kwargs):
        return self._call_with(fn, attempts=4, **kwargs)

    def _call_with(self, fn, *, attempts: int, **kwargs):
        self._limiter.wait()
        return call_with_backoff(fn, attempts=attempts, **kwargs)

    # ---- IngestionAdapter 协议实现 ----

    def fetch_calendar(self) -> pd.DataFrame:
        return self._call(ak.tool_trade_date_hist_sina)

    def fetch_daily(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        ak_symbol = _to_akshare_symbol(symbol)
        df = self._call(
            ak.stock_zh_a_daily,
            symbol=ak_symbol,
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
        )
        return _normalize_daily(df, symbol)

    def fetch_events(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        df = self._call(ak.stock_fhps_detail_em, symbol=symbol.split(".")[0])
        return parse_akshare_events(df, symbol, start, end)

    def fetch_financials(self, symbol: str, start_year: int | None = None) -> list[FinancialReport]:
        """同花顺财务摘要（按报告期）。公告日缺失时按法定截止日保守回退。"""
        code = symbol.split(".")[0]
        df = self._call(
            ak.stock_financial_abstract_ths,
            symbol=code,
            indicator="按报告期",
        )
        reports = parse_akshare_financials(df, symbol)
        if start_year is not None:
            reports = [item for item in reports if int(item.report_period[:4]) >= start_year]
        return reports

    def fetch_balance_sheet(self, report_date: str) -> pd.DataFrame:
        """东财资产负债表（按报告期，全市场一次返回）。report_date 形如 20240331。"""
        return self._call(ak.stock_zcfz_em, date=report_date)

    def fetch_valuation(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """东财历史估值 → [trade_date, pe_ttm, pb]。"""
        df = self._call(ak.stock_value_em, symbol=symbol.split(".")[0])
        if df is None or df.empty:
            return pd.DataFrame(columns=pd.Index(["trade_date", "pe_ttm", "pb"]))
        required = {"数据日期", "PE(TTM)", "市净率"}
        missing = required - set(df.columns)
        if missing:
            raise ValueError(f"stock_value_em 缺失字段 {sorted(missing)}（接口变更？）")
        out = pd.DataFrame(
            {
                "trade_date": pd.to_datetime(df["数据日期"]).dt.date,
                "pe_ttm": pd.to_numeric(df["PE(TTM)"], errors="coerce"),
                "pb": pd.to_numeric(df["市净率"], errors="coerce"),
            }
        )
        out = out[(out["trade_date"] >= start) & (out["trade_date"] <= end)]
        return out.sort_values("trade_date").reset_index(drop=True)

    def fetch_sw_industry(self) -> pd.DataFrame:
        """申万二级行业成分 → [symbol, sw_code, sw_name, effective_date]。

        sw_name 取二级行业所属一级行业，effective_date 取成分计入日期。
        """
        second = self._call(ak.sw_index_second_info)
        required = {"行业代码", "行业名称", "上级行业"}
        missing = required - set(second.columns)
        if missing:
            raise ValueError(f"sw_index_second_info 缺失字段 {sorted(missing)}（接口变更？）")
        frames: list[pd.DataFrame] = []
        for _, row in second.iterrows():
            raw_code = str(row["行业代码"]).split(".")[0]
            cons = self._call(ak.index_component_sw, symbol=raw_code)
            if cons is None or cons.empty:
                continue
            if not {"证券代码", "计入日期"} <= set(cons.columns):
                raise ValueError("index_component_sw 缺失字段（接口变更？）")
            frames.append(
                pd.DataFrame(
                    {
                        "symbol": [to_symbol(str(code).zfill(6)) for code in cons["证券代码"]],
                        "sw_code": raw_code,
                        "sw_name": str(row["上级行业"]),
                        "effective_date": pd.to_datetime(cons["计入日期"]).dt.date,
                    }
                )
            )
        if not frames:
            return pd.DataFrame(
                columns=pd.Index(["symbol", "sw_code", "sw_name", "effective_date"])
            )
        out = pd.concat(frames, ignore_index=True)
        return out.drop_duplicates(subset=["symbol", "sw_code", "effective_date"])

    def fetch_fund_flow_rank(self, trade_date: date) -> pd.DataFrame:
        """全市场当日资金流 → [trade_date, symbol, main_net_amount, source]。

        主源东财排行，失败切同花顺即时排行（同花顺净额为全单净额口径）。
        """
        try:
            df = self._call(ak.stock_individual_fund_flow_rank, indicator="今日")
            if df is not None and not df.empty:
                return parse_fund_flow_rank(df, trade_date, "akshare_em")
        except Exception as exc:  # noqa: BLE001 - 主源失败切备源
            logger.warning("东财资金流排行失败（{}），切同花顺", exc)
        df = self._call(ak.stock_fund_flow_individual, symbol="即时")
        return parse_fund_flow_rank(df, trade_date, "akshare_ths")

    def fetch_fund_flow_history(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """个股历史资金流（东财）→ [trade_date, symbol, main_net_amount, source]。"""
        code, exchange = symbol.split(".")
        market = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(exchange.upper())
        if market is None:
            raise ValueError(f"无法识别交易所: {symbol}")
        df = self._call(ak.stock_individual_fund_flow, stock=code, market=market)
        return parse_fund_flow_history(df, symbol, start, end, source="akshare_em")

    def fetch_concept_members(
        self,
        limit: int | None = None,
        *,
        source: str = "auto",
    ) -> pd.DataFrame:
        """概念板块成分 → [concept_name, symbol, source]。

        主源东财（`stock_board_concept_*_em`），网络受限时切新浪概念板块。
        东财在部分环境会拒绝连接，调用方需容忍空结果。
        """
        if source not in {"auto", "em", "sina"}:
            raise ValueError(f"未知概念源 {source!r}，可选 auto/em/sina")
        if source in {"auto", "em"}:
            try:
                return self._fetch_concept_members_em(limit)
            except Exception as exc:  # noqa: BLE001 - 主源失败切新浪
                if source == "em":
                    raise
                logger.warning("东财概念成分不可用（{}），切新浪概念板块", exc)
        frame = self._fetch_concept_members_sina(limit)
        if frame.empty:
            raise ValueError("概念成分两个来源均为空（东财/新浪）")
        return frame

    def _fetch_concept_members_em(self, limit: int | None) -> pd.DataFrame:
        names = self._call_with(ak.stock_board_concept_name_em, attempts=1)
        if names is None or names.empty or "板块名称" not in names.columns:
            raise ValueError("stock_board_concept_name_em 返回异常（接口变更或网络受限）")
        frames: list[pd.DataFrame] = []
        for concept in list(names["板块名称"])[: limit or None]:
            cons = self._call_with(ak.stock_board_concept_cons_em, attempts=1, symbol=concept)
            if cons is None or cons.empty or "代码" not in cons.columns:
                continue
            frames.append(
                pd.DataFrame(
                    {
                        "concept_name": str(concept),
                        "symbol": [to_symbol(str(code).zfill(6)) for code in cons["代码"]],
                        "source": "akshare_em",
                    }
                )
            )
        if not frames:
            return pd.DataFrame(columns=pd.Index(["concept_name", "symbol", "source"]))
        return pd.concat(frames, ignore_index=True)

    def _fetch_concept_members_sina(self, limit: int | None) -> pd.DataFrame:
        spots = self._call(ak.stock_sector_spot, indicator="概念")
        required = {"label", "板块"}
        missing = required - set(spots.columns)
        if spots is None or spots.empty or missing:
            raise ValueError("stock_sector_spot(概念) 返回异常（接口变更？）")

        frames: list[pd.DataFrame] = []
        for _, row in spots.head(limit or len(spots)).iterrows():
            concept = str(row["板块"])
            try:
                cons = self._call_with(ak.stock_sector_detail, attempts=2, sector=str(row["label"]))
            except Exception as exc:  # noqa: BLE001 - 单板块失败不阻断全量
                logger.warning("新浪概念 {} 成分抓取失败：{}", concept, exc)
                continue
            if cons is None or cons.empty or "code" not in cons.columns:
                continue
            frames.append(
                pd.DataFrame(
                    {
                        "concept_name": concept,
                        "symbol": [_from_sina_symbol(str(code)) for code in cons["code"]],
                        "source": "akshare_sina",
                    }
                )
            )
        if not frames:
            return pd.DataFrame(columns=pd.Index(["concept_name", "symbol", "source"]))
        return (
            pd.concat(frames, ignore_index=True)
            .drop_duplicates(subset=["concept_name", "symbol"])
            .reset_index(drop=True)
        )

    # ---- 额外能力 ----

    def fetch_index_members(self, index_code: str = "000300") -> pd.DataFrame:
        """中证官网最新成分与权重 → [symbol, name, weight, snap_date]。"""
        df = self._call(ak.index_stock_cons_weight_csindex, symbol=index_code)
        required = {"成分券代码", "成分券名称", "权重", "日期"}
        missing = required - set(df.columns)
        if missing:
            raise ValueError(
                f"index_stock_cons_weight_csindex 缺失字段 {sorted(missing)}（接口变更？）"
            )
        return pd.DataFrame(
            {
                "symbol": [to_symbol(str(code).zfill(6)) for code in df["成分券代码"]],
                "name": df["成分券名称"],
                "weight": pd.to_numeric(df["权重"], errors="coerce"),
                "snap_date": pd.to_datetime(df["日期"]).dt.date,
            }
        )

    def fetch_index_daily(self, index_code: str, start: date, end: date) -> pd.DataFrame:
        """东方财富指数日线 → [trade_date, open, high, low, close, volume, amount]。"""
        code = index_code.split(".")[0]
        df = self._call(
            ak.index_zh_a_hist,
            symbol=code,
            period="daily",
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
        )
        required = {"日期", "开盘", "收盘", "最高", "最低", "成交量", "成交额"}
        missing = required - set(df.columns)
        if missing:
            raise ValueError(f"index_zh_a_hist 缺失字段 {sorted(missing)}（接口变更？）")
        out = pd.DataFrame(
            {
                "trade_date": pd.to_datetime(df["日期"]).dt.date,
                "open": pd.to_numeric(df["开盘"], errors="coerce"),
                "high": pd.to_numeric(df["最高"], errors="coerce"),
                "low": pd.to_numeric(df["最低"], errors="coerce"),
                "close": pd.to_numeric(df["收盘"], errors="coerce"),
                "volume": pd.to_numeric(df["成交量"], errors="coerce"),
                "amount": pd.to_numeric(df["成交额"], errors="coerce"),
            }
        )
        return out.sort_values("trade_date").reset_index(drop=True)  # type: ignore[arg-type]

    def fetch_stock_list(self) -> pd.DataFrame:
        """三交易所官方列表 → [symbol, name, exchange, board, list_date]。"""
        frames = []
        for board in ("主板A股", "科创板"):
            df = self._call(ak.stock_info_sh_name_code, symbol=board)
            frames.append(
                pd.DataFrame(
                    {
                        "symbol": [to_symbol(c) for c in df["证券代码"]],
                        "name": df["证券简称"],
                        "exchange": "SH",
                        "board": "科创板" if board == "科创板" else "主板",
                        "list_date": pd.to_datetime(df["上市日期"]).dt.date,
                    }
                )
            )
        sz = self._call(ak.stock_info_sz_name_code, symbol="A股列表")
        frames.append(
            pd.DataFrame(
                {
                    "symbol": [to_symbol(c) for c in sz["A股代码"]],
                    "name": sz["A股简称"],
                    "exchange": "SZ",
                    "board": sz["板块"].replace({"主板": "主板", "创业板": "创业板"}),
                    "list_date": pd.to_datetime(sz["A股上市日期"]).dt.date,
                }
            )
        )
        bj = self._call(ak.stock_info_bj_name_code)
        frames.append(
            pd.DataFrame(
                {
                    "symbol": [to_symbol(c) for c in bj["证券代码"]],
                    "name": bj["证券简称"],
                    "exchange": "BJ",
                    "board": "北交所",
                    "list_date": pd.to_datetime(bj["上市日期"]).dt.date,
                }
            )
        )
        out = pd.concat(frames, ignore_index=True)
        return out.drop_duplicates(subset="symbol", keep="last")
