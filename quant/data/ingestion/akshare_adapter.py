"""AkShare 主源适配器。

已实现：交易日历、股票列表（含板块/上市日期）、不复权日线。
待后续票交付：除权除息事件（票 05）、财务三大报表（票 07）。

口径注意：stock_zh_a_daily 的成交量单位为「股」，需÷100 转为「手」；turnover 为「小数」
换手率（0.0096 = 0.96%），与 baostock 的百分比口径换算后同列入库（票 56）——
与详细设计 §5.1 一致，全系统唯一入库口径：只存不复权价。
"""

from __future__ import annotations

import re
from datetime import date
from io import StringIO
from typing import Any, cast

import akshare as ak
import pandas as pd
import requests

from quant.core.logger import logger
from quant.data.etf_share import CORE_ETFS, EtfShareRecord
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

COMPANY_PROFILE_FIELDS = (
    "full_name",
    "legal_representative",
    "chairman",
    "general_manager",
    "secretary",
    "phone",
    "email",
    "website",
    "registered_address",
    "main_business",
    "business_scope",
    "introduction",
)
_CNINFO_COMPANY_COLUMNS = {
    "full_name": ("公司名称", "公司全称"),
    "legal_representative": ("法人代表", "法定代表人"),
    "chairman": ("董事长",),
    "general_manager": ("总经理",),
    "secretary": ("董事会秘书", "董秘"),
    "phone": ("联系电话", "电话"),
    "email": ("电子邮箱", "邮箱"),
    "website": ("官方网站", "官网"),
    "registered_address": ("注册地址",),
    "main_business": ("主营业务",),
    "business_scope": ("经营范围",),
    "introduction": ("机构简介", "公司简介"),
}
_THS_COMPANY_COLUMNS = {
    "main_business": ("主营业务",),
    "business_scope": ("经营范围",),
}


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


def _optional_symbol(code: str) -> str | None:
    """to_symbol 的宽松版本：认不出的代码返回 None，由调用方跳过。"""
    try:
        return to_symbol(code)
    except ValueError:
        return None


def _from_sina_symbol(value: str) -> str:
    """新浪代码（sh600000 / sz000001）→ 统一 symbol。"""
    text = str(value).strip()
    prefix = text[:2].lower()
    if prefix in {"sh", "sz", "bj"}:
        return to_symbol(text[2:])
    return to_symbol(text)


def _etf_symbol(value: object, exchange: str) -> str:
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    if not text.isdigit():
        return ""
    return f"{text.zfill(6)}.{exchange}"


def _optional_float(value: object) -> float | None:
    if value is None or bool(pd.isna(value)):
        return None
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _normalize_company_profile(
    frame: pd.DataFrame | None,
    columns: dict[str, tuple[str, ...]],
) -> dict[str, str | None]:
    """把公司资料源字段映射为固定字段，空值与冗余空白统一为 None/单空格。"""
    normalized: dict[str, str | None] = dict.fromkeys(COMPANY_PROFILE_FIELDS)
    if frame is None or frame.empty:
        return normalized
    row = frame.iloc[0]
    for field, aliases in columns.items():
        for alias in aliases:
            if alias not in frame.columns:
                continue
            value = row[alias]
            if value is None or bool(pd.isna(value)):
                continue
            text = " ".join(str(value).split())
            if text:
                normalized[field] = text
                break
    return normalized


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
    if df.empty:
        # 停牌或复牌当日数据未发布时新浪会返回空表，保持空表让编排按空数据判定。
        return pd.DataFrame(
            columns=pd.Index(
                [
                    *_DAILY_COLUMNS.values(),
                    "amplitude",
                    "pct_change",
                    "change",
                ]
            )
        )
    out = df.rename(columns=_DAILY_COLUMNS)
    missing = set(_DAILY_COLUMNS) - set(df.columns)
    if missing:
        raise ValueError(f"stock_zh_a_daily 缺失关键字段 {sorted(missing)}（接口变更？）")
    out = out[list(_DAILY_COLUMNS.values())]
    out["date"] = pd.to_datetime(out["date"]).dt.date  # type: ignore[union-attr]
    out["volume"] = (out["volume"] / 100).round(0).astype(int)  # 股→手
    # 新浪 turnover 本来就是小数（0.0096 = 0.96%），这里只守口径，不换算（票 56）
    out["turnover_rate"] = check_turnover_fraction(
        cast(pd.Series, out["turnover_rate"]), source="akshare", symbol=symbol
    )
    # 计算衍生字段
    prev_close = out["close"].shift(1)  # type: ignore[union-attr]
    out["amplitude"] = ((out["high"] - out["low"]) / prev_close * 100).round(2)
    out["pct_change"] = ((out["close"] - prev_close) / prev_close * 100).round(2)
    out["change"] = (out["close"] - prev_close).round(2)
    # 首日无前收，填 0
    out.loc[out.index[0], ["amplitude", "pct_change", "change"]] = 0.0
    return out.sort_values(by="date").reset_index(drop=True)  # type: ignore[arg-type]


def _ths_cookie() -> str:
    import py_mini_racer
    from akshare.datasets import get_ths_js

    js_code = py_mini_racer.MiniRacer()
    js_code.eval(get_ths_js().read_text(encoding="utf-8"))
    return str(js_code.call("v"))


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

        def _retryable(exc: Exception) -> bool:
            # 新浪对 CDR（如 689009 九号公司）的股本接口返回 null，akshare 解析必失败；
            # 这类确定性错误重试只会白等 ~15s，立即交给 baostock。
            if "JSONDecodeError" in repr(exc):
                logger.warning("{} 新浪日线解析失败（可能为 CDR 股本缺失），不再重试", symbol)
                return False
            return True

        df = self._call_with(
            ak.stock_zh_a_daily,
            attempts=4,
            retry_if=_retryable,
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

    def fetch_company_profile(self, symbol: str) -> dict[str, Any]:
        """合并巨潮公司概况与同花顺主营介绍，单源失败不影响另一来源。"""
        code = symbol.split(".")[0]
        payload: dict[str, str | None] = dict.fromkeys(COMPANY_PROFILE_FIELDS)
        sources: list[str] = []
        warnings: list[str] = []
        requests = (
            ("巨潮资讯", ak.stock_profile_cninfo, _CNINFO_COMPANY_COLUMNS),
            ("同花顺", ak.stock_zyjs_ths, _THS_COMPANY_COLUMNS),
        )
        for source, fetch, columns in requests:
            try:
                frame = self._call(fetch, symbol=code)
                normalized = _normalize_company_profile(frame, columns)
                if not any(value is not None for value in normalized.values()):
                    raise ValueError("接口未返回有效公司资料")
            except Exception as exc:  # noqa: BLE001 - 公司资料允许单源降级
                warning = f"{source}公司资料获取失败：{exc}"
                warnings.append(warning)
                logger.warning("股票 {} {}", symbol, warning)
                continue
            sources.append(source)
            for field, value in normalized.items():
                if value is not None:
                    payload[field] = value
        return {
            "payload": payload,
            "source": "、".join(sources) if sources else None,
            "warnings": warnings,
        }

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
        out = cast(pd.DataFrame, out[(out["trade_date"] >= start) & (out["trade_date"] <= end)])
        return out.sort_values("trade_date").reset_index(drop=True)

    def fetch_sw_industry(self) -> pd.DataFrame:
        """申万二级行业成分 → [symbol, sw_code, sw_name, parent_name, effective_date]。

        sw_name 取**二级**行业名（如"半导体"），parent_name 取一级（如"电子"）；
        早期版本把 sw_name 写成了上级行业，导致 801081 显示成"电子"。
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
                        "sw_name": str(row["行业名称"]),
                        "parent_name": str(row["上级行业"]),
                        "effective_date": pd.to_datetime(cons["计入日期"]).dt.date,
                    }
                )
            )
        if not frames:
            return pd.DataFrame(
                columns=pd.Index(["symbol", "sw_code", "sw_name", "parent_name", "effective_date"])
            )
        out = pd.concat(frames, ignore_index=True)
        return out.drop_duplicates(subset=["symbol", "sw_code", "effective_date"])

    def fetch_em_board_members(self, *, page_size: int = 500) -> pd.DataFrame:
        """东财个股板块归属全表 → [symbol, board_code, board_name, board_type, board_level]。

        走 datacenter-web 的 RPT_F10_CORETHEME_BOARDTYPE（个股→板块正查，约 10.5 万行），
        比逐个板块拉成分快得多；push2 的板块接口在部分网络下不可达，这条通道更稳。

        board_type: 「行业」/「板块」(地域)/空(概念主题)；board_level 仅行业有 1/2/3 级。
        """
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
        columns = "SECURITY_CODE,BOARD_CODE,BOARD_NAME,BOARD_TYPE,BOARD_LEVEL"
        frames: list[pd.DataFrame] = []
        page = 1
        pages = 1
        while page <= pages:
            params = {
                "reportName": "RPT_F10_CORETHEME_BOARDTYPE",
                "columns": columns,
                "pageSize": page_size,
                "pageNumber": page,
                "sortColumns": "SECURITY_CODE",
                "sortTypes": 1,
            }
            payload = call_with_backoff(
                lambda request_params=params: self._get_json(url, request_params),
                attempts=4,
            )
            result = payload.get("result") or {}
            pages = int(result.get("pages") or 1)
            rows = result.get("data") or []
            if not rows:
                break
            frames.append(pd.DataFrame(rows))
            page += 1
        if not frames:
            return pd.DataFrame(
                columns=pd.Index(
                    ["symbol", "board_code", "board_name", "board_type", "board_level"]
                )
            )
        raw = pd.concat(frames, ignore_index=True)
        symbols = [_optional_symbol(str(code).zfill(6)) for code in raw["SECURITY_CODE"]]
        out = pd.DataFrame(
            {
                "symbol": symbols,
                "board_code": raw["BOARD_CODE"].astype(str),
                "board_name": raw["BOARD_NAME"].astype(str),
                "board_type": raw["BOARD_TYPE"].fillna("").astype(str),
                "board_level": pd.to_numeric(raw["BOARD_LEVEL"], errors="coerce"),
            }
        )
        # B 股（200xxx/900xxx）等非 A 股代码不在股票池，跳过而不是整批失败
        out = out.dropna(subset=["symbol"])
        return out.drop_duplicates(subset=["symbol", "board_code"]).reset_index(drop=True)

    @staticmethod
    def _get_json(url: str, params: dict[str, Any]) -> dict[str, Any]:
        response = requests.get(url, params=params, timeout=30)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("success") is False:
            raise ValueError(f"东财数据中心返回异常：{str(payload)[:120]}")
        return payload

    def fetch_fund_flow_rank(self, trade_date: date) -> pd.DataFrame:
        """全市场当日资金流 → [trade_date, symbol, main_net_amount, source]。

        主源东财排行，失败切同花顺即时排行（同花顺净额为全单净额口径）。
        同花顺接口只有「即时」快照，无法按历史日期取数；历史日期一律拒绝，
        否则会把当前快照写到过去日期（曾造成 9-11 月连续数十天同一数值）。
        """
        try:
            df = self._call(ak.stock_individual_fund_flow_rank, indicator="今日")
            if df is not None and not df.empty:
                return parse_fund_flow_rank(df, trade_date, "akshare_em")
        except Exception as exc:  # noqa: BLE001 - 主源失败切备源
            logger.warning("东财资金流排行失败（{}），切同花顺", exc)
        if trade_date != date.today():
            raise RuntimeError(f"同花顺即时资金流只能用于当日，拒绝写入历史日期 {trade_date}")
        df = self._call(ak.stock_fund_flow_individual, symbol="即时")
        return parse_fund_flow_rank(df, trade_date, "akshare_ths")

    def fetch_fund_flow_history(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """个股历史资金流（东财）→ [trade_date, symbol, main_net_amount, source]。"""
        code, exchange = symbol.split(".")
        market = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(exchange.upper())
        if market is None:
            raise ValueError(f"无法识别交易所: {symbol}")
        df = self._call_with(ak.stock_individual_fund_flow, attempts=2, stock=code, market=market)
        return parse_fund_flow_history(df, symbol, start, end, source="akshare_em")

    def fetch_fund_flow_snapshot(self) -> pd.DataFrame:
        """东财数据中心当日全市场主力净流入快照 → [trade_date, symbol, main_net_amount, source]。

        走 datacenter-web 域名，与 push2his 历史接口互相独立：历史接口被拦截时，
        仍能拿到最近一个交易日的全市场主力净额（PRIME_INFLOW = 超大单 + 大单）。
        """
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://data.eastmoney.com/",
        }
        rows: list[dict[str, Any]] = []
        page = 1
        total_pages = 1
        while page <= total_pages and page <= 60:
            response = self._call_with(
                requests.get,
                attempts=2,
                url=url,
                params={
                    "reportName": "RPT_DMSK_TS_STOCKNEW",
                    "columns": "SECUCODE,TRADE_DATE,PRIME_INFLOW",
                    "pageSize": "500",
                    "pageNumber": str(page),
                },
                headers=headers,
                timeout=30,
            )
            response.raise_for_status()
            payload = response.json()
            result = payload.get("result") or {}
            batch = result.get("data") or []
            if not batch:
                break
            total_pages = int(result.get("pages") or 1)
            for item in batch:
                symbol = str(item.get("SECUCODE") or "").strip()
                raw_date = str(item.get("TRADE_DATE") or "")[:10]
                amount = item.get("PRIME_INFLOW")
                if not symbol or not raw_date or amount is None:
                    continue
                try:
                    day = date.fromisoformat(raw_date)
                except ValueError:
                    continue
                rows.append(
                    {
                        "trade_date": day,
                        "symbol": symbol,
                        "main_net_amount": float(amount),
                        "source": "em_datacenter",
                    }
                )
            page += 1
        if not rows:
            raise RuntimeError("东财数据中心资金流快照为空")
        frame = pd.DataFrame(rows)
        return cast(pd.DataFrame, frame[["trade_date", "symbol", "main_net_amount", "source"]])

    def fetch_concept_members(
        self,
        limit: int | None = None,
        *,
        source: str = "auto",
    ) -> pd.DataFrame:
        """概念板块成分 → [concept_name, symbol, source]。

        auto 按东财、同花顺、新浪顺序整源回退。任一来源必须拿齐所选概念，
        单板块或单页失败会中止该来源，避免把残缺数据写成完整快照。
        """
        if source not in {"auto", "em", "ths", "sina"}:
            raise ValueError(f"未知概念源 {source!r}，可选 auto/em/ths/sina")
        fetchers = (
            ("em", "东财", self._fetch_concept_members_em),
            ("ths", "同花顺", self._fetch_concept_members_ths),
            ("sina", "新浪", self._fetch_concept_members_sina),
        )
        selected = (
            fetchers if source == "auto" else tuple(item for item in fetchers if item[0] == source)
        )
        errors: list[str] = []
        last_error: Exception | None = None
        for _, label, fetch in selected:
            try:
                frame = fetch(limit)
                if frame.empty:
                    raise ValueError(f"{label}概念成分为空")
                return frame
            except Exception as exc:  # noqa: BLE001 - auto 整源失败才切下一来源
                if source != "auto":
                    raise
                last_error = exc
                errors.append(f"{label}: {exc}")
                logger.warning("{}概念成分不可用（{}），切下一概念源", label, exc)
        raise RuntimeError("概念成分全部来源失败：" + "；".join(errors)) from last_error

    def _fetch_concept_members_em(self, limit: int | None) -> pd.DataFrame:
        name_rows, total = self._fetch_em_concept_page("m:90 t:3 f:!50", 1)
        names = list(name_rows)
        page = 2
        while len(names) < total:
            rows, _ = self._fetch_em_concept_page("m:90 t:3 f:!50", page)
            names.extend(rows)
            page += 1

        frames: list[pd.DataFrame] = []
        for item in names[: limit or None]:
            concept = str(item.get("f14") or "").strip()
            code = str(item.get("f12") or "").strip()
            if not concept or not code:
                raise ValueError("东财概念列表存在空名称或代码")
            try:
                rows, expected = self._fetch_em_concept_page(f"b:{code} f:!50", 1)
                members = list(rows)
                member_page = 2
                while len(members) < expected:
                    rows, _ = self._fetch_em_concept_page(f"b:{code} f:!50", member_page)
                    members.extend(rows)
                    member_page += 1
                if not members:
                    raise ValueError("成分表为空")
                symbols = [to_symbol(str(member["f12"]).zfill(6)) for member in members]
            except Exception as exc:  # noqa: BLE001 - 补充板块上下文后显式失败
                logger.error("东财概念 {} 成分抓取失败：{}", concept, exc)
                raise RuntimeError(
                    f"东财概念 {concept} 成分抓取失败，已中止以避免不完整快照"
                ) from exc
            frames.append(
                pd.DataFrame(
                    {
                        "concept_name": concept,
                        "symbol": symbols,
                        "source": "akshare_em",
                    }
                )
            )
        if not frames:
            return pd.DataFrame(columns=pd.Index(["concept_name", "symbol", "source"]))
        return pd.concat(frames, ignore_index=True)

    def _fetch_em_concept_page(self, market_filter: str, page: int) -> tuple[list[dict], int]:
        last_error: Exception | None = None
        for host in ("79.push2", "17.push2", "29.push2", "push2"):
            try:
                response = self._call_with(
                    requests.get,
                    attempts=1,
                    url=f"https://{host}.eastmoney.com/api/qt/clist/get",
                    params={
                        "pn": str(page),
                        "pz": "100",
                        "po": "1",
                        "np": "1",
                        "ut": "bd1d9ddb04089700cf9c27f6f7426281",
                        "fltt": "2",
                        "invt": "2",
                        "fid": "f12",
                        "fs": market_filter,
                        "fields": "f12,f14",
                    },
                    headers={
                        "User-Agent": "Mozilla/5.0",
                        "Referer": "https://quote.eastmoney.com/",
                    },
                    timeout=30,
                )
                response.raise_for_status()
                payload = response.json()
                data = payload.get("data") or {}
                rows = data.get("diff") or []
                total = int(data.get("total") or 0)
                if payload.get("rc") != 0 or not isinstance(rows, list) or (total > 0 and not rows):
                    raise ValueError(f"东财概念第 {page} 页返回异常")
                return rows, total
            except Exception as exc:  # noqa: BLE001 - 东财节点失败时切换下一节点
                last_error = exc
        raise RuntimeError(f"东财概念第 {page} 页全部节点失败") from last_error

    def _fetch_concept_members_ths(self, limit: int | None) -> pd.DataFrame:
        names = self._call(ak.stock_board_concept_name_ths)
        required = {"name", "code"}
        if names is None or names.empty or not required <= set(names.columns):
            raise ValueError("stock_board_concept_name_ths 返回异常（接口变更？）")

        frames: list[pd.DataFrame] = []
        for _, row in names.head(limit or len(names)).iterrows():
            concept = str(row["name"]).strip()
            code = str(row["code"]).strip()
            if not concept or not code:
                raise ValueError("同花顺概念列表存在空名称或代码")
            page = 1
            total_pages: int | None = None
            while total_pages is None or page <= total_pages:
                try:
                    table, parsed_total = self._fetch_ths_concept_page(code, page)
                    symbols = [
                        to_symbol(str(value).removesuffix(".0").zfill(6)) for value in table["代码"]
                    ]
                except Exception as exc:  # noqa: BLE001 - 缺任一页都不能形成完整快照
                    logger.error("同花顺概念 {}({}) 第 {} 页抓取失败：{}", concept, code, page, exc)
                    raise RuntimeError(
                        f"同花顺概念 {concept}({code}) 第 {page} 页抓取失败，已中止以避免不完整快照"
                    ) from exc
                if total_pages is None:
                    total_pages = parsed_total
                frames.append(
                    pd.DataFrame(
                        {
                            "concept_name": concept,
                            "symbol": symbols,
                            "source": "akshare_ths",
                        }
                    )
                )
                page += 1
        if not frames:
            return pd.DataFrame(columns=pd.Index(["concept_name", "symbol", "source"]))
        return (
            pd.concat(frames, ignore_index=True)
            .drop_duplicates(subset=["concept_name", "symbol"])
            .reset_index(drop=True)
        )

    def _fetch_ths_concept_page(self, code: str, page: int) -> tuple[pd.DataFrame, int]:
        return self._call_with(
            self._fetch_ths_concept_page_once,
            attempts=3,
            code=code,
            page=page,
        )

    def _fetch_ths_concept_page_once(self, code: str, page: int) -> tuple[pd.DataFrame, int]:
        base_url = f"https://q.10jqka.com.cn/gn/detail/code/{code}/"
        url = base_url if page == 1 else f"{base_url}page/{page}/"
        response = self._call_with(
            requests.get,
            attempts=1,
            url=url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "Referer": base_url,
                "Cookie": f"v={_ths_cookie()}",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=30,
        )
        response.raise_for_status()
        response.encoding = "gbk"
        try:
            tables = pd.read_html(StringIO(response.text))
        except ValueError as exc:
            raise ValueError(f"同花顺第 {page} 页未返回成分表") from exc
        matches = [table for table in tables if "代码" in table.columns]
        if not matches or matches[0].empty:
            raise ValueError(f"同花顺第 {page} 页成分表为空或缺失代码字段")
        table = matches[0]
        page_info = re.search(
            r"<span class=[\"']page_info[\"']>\s*(\d+)\s*/\s*(\d+)\s*</span>",
            response.text,
        )
        if page_info is None:
            if page > 1 or "changePage" in response.text:
                raise ValueError(f"同花顺第 {page} 页缺少分页信息")
            return table, 1
        current_page, total_pages = map(int, page_info.groups())
        if current_page != page or total_pages < page:
            raise ValueError(
                f"同花顺分页信息异常：请求第 {page} 页，返回 {current_page}/{total_pages}"
            )
        return table, total_pages

    def _fetch_concept_members_sina(self, limit: int | None) -> pd.DataFrame:
        spots = self._call(ak.stock_sector_spot, indicator="概念")
        required = {"label", "板块"}
        if spots is None or spots.empty or not required <= set(spots.columns):
            raise ValueError("stock_sector_spot(概念) 返回异常（接口变更？）")

        frames: list[pd.DataFrame] = []
        for _, row in spots.head(limit or len(spots)).iterrows():
            concept = str(row["板块"])
            try:
                cons = self._call_with(ak.stock_sector_detail, attempts=2, sector=str(row["label"]))
                if cons is None or cons.empty or "code" not in cons.columns:
                    raise ValueError("成分表为空或缺失 code 字段")
                symbols = [_from_sina_symbol(str(code)) for code in cons["code"]]
            except Exception as exc:  # noqa: BLE001 - 单板块失败必须显式中止
                logger.error("新浪概念 {} 成分抓取失败：{}", concept, exc)
                raise RuntimeError(
                    f"新浪概念 {concept} 成分抓取失败，已中止以避免不完整快照"
                ) from exc
            frames.append(
                pd.DataFrame(
                    {
                        "concept_name": concept,
                        "symbol": symbols,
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

    def fetch_index_daily_sina(self, index_code: str, start: date, end: date) -> pd.DataFrame:
        """新浪指数日线兜底：无成交额字段，amount 留空；覆盖科创板/北证等东财缺数据的指数。"""
        code, exchange = index_code.split(".")
        df = self._call(ak.stock_zh_index_daily, symbol=f"{exchange.lower()}{code}")
        if df is None or df.empty:
            raise ValueError(f"{index_code} 新浪指数日线为空")
        out = pd.DataFrame(
            {
                "trade_date": pd.to_datetime(df["date"]).dt.date,
                "open": pd.to_numeric(df["open"], errors="coerce"),
                "high": pd.to_numeric(df["high"], errors="coerce"),
                "low": pd.to_numeric(df["low"], errors="coerce"),
                "close": pd.to_numeric(df["close"], errors="coerce"),
                "volume": pd.to_numeric(df["volume"], errors="coerce"),
                "amount": float("nan"),
            }
        )
        mask = (out["trade_date"] >= start) & (out["trade_date"] <= end)
        return out.loc[mask].sort_values("trade_date").reset_index(drop=True)

    def fetch_etf_shares(self, trade_date: date) -> list[EtfShareRecord]:
        """沪深交易所核心 ETF 日份额，并用东财/新浪日行情补成交均价。"""
        day = trade_date.strftime("%Y%m%d")
        sse = self._call(ak.fund_etf_scale_sse, date=day)
        szse = self._call(
            ak.fund_scale_daily_szse,
            start_date=day,
            end_date=day,
            symbol="ETF",
        )
        records: dict[str, EtfShareRecord] = {}
        for exchange, frame, has_date in (("SH", sse, False), ("SZ", szse, True)):
            if frame is None or frame.empty:
                continue
            required = {"基金代码", "基金简称", "基金份额"}
            if has_date:
                required.add("日期")
            missing = required - set(frame.columns)
            if missing:
                raise ValueError(f"ETF 份额接口缺失字段 {sorted(missing)}（接口变更？）")
            for row in frame.to_dict("records"):
                if has_date:
                    row_date = pd.to_datetime(row.get("日期"), errors="coerce")
                    if pd.isna(row_date) or row_date.date() != trade_date:
                        continue
                symbol = _etf_symbol(row.get("基金代码"), exchange)
                if symbol not in CORE_ETFS:
                    continue
                shares = _optional_float(row.get("基金份额"))
                if shares is None:
                    continue
                raw_name = row.get("基金简称")
                name = "" if raw_name is None or pd.isna(raw_name) else str(raw_name).strip()
                records[symbol] = EtfShareRecord(
                    trade_date=trade_date,
                    symbol=symbol,
                    name=name or CORE_ETFS[symbol],
                    shares=shares,
                )

        for symbol, record in records.items():
            record.reference_price = self._fetch_etf_reference_price(symbol, trade_date)
        return [records[symbol] for symbol in CORE_ETFS if symbol in records]

    def _fetch_etf_reference_price(self, symbol: str, trade_date: date) -> float | None:
        day = trade_date.strftime("%Y%m%d")
        date_column, amount_column, volume_column = "日期", "成交额", "成交量"
        volume_multiplier = 100  # 东财成交量单位为手。
        try:
            frame = self._call(
                ak.fund_etf_hist_em,
                symbol=symbol.split(".")[0],
                period="daily",
                start_date=day,
                end_date=day,
                adjust="",
            )
        except Exception as exc:  # noqa: BLE001 - 主行情源失败切新浪
            logger.warning("{} 东财 ETF 日行情失败（{}），切新浪", symbol, exc)
            date_column, amount_column, volume_column = "date", "amount", "volume"
            volume_multiplier = 1  # 新浪成交量单位为股。
            try:
                code, exchange = symbol.split(".")
                frame = self._call(
                    ak.fund_etf_hist_sina,
                    symbol=f"{exchange.lower()}{code}",
                )
            except Exception as fallback_exc:  # noqa: BLE001 - 份额记录仍保留
                logger.warning("{} 新浪 ETF 日行情失败：{}", symbol, fallback_exc)
                return None
        if frame is None or frame.empty:
            return None
        required = {date_column, amount_column, volume_column}
        missing = required - set(frame.columns)
        if missing:
            logger.warning("{} ETF 日行情缺失字段 {}", symbol, sorted(missing))
            return None
        dates = pd.to_datetime(frame[date_column], errors="coerce").dt.date
        matched = frame.loc[dates == trade_date]
        if matched.empty:
            return None
        row = matched.iloc[-1]
        amount = _optional_float(row[amount_column])
        volume = _optional_float(row[volume_column])
        if amount is None or volume is None or volume <= 0:
            return None
        return amount / (volume * volume_multiplier)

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
