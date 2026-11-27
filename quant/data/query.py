"""QueryAdapter：全系统唯一读库入口。

策略/因子/回测一律经此层取数；回测期间禁止返源拉数、禁止实时外网补数。
底层存储：PG（元数据）+ Parquet（时序）+ DuckDB（分析查询）。

接口：
- get_price(symbols, start, end, adjust) → 运行时复权
- get_financial(symbol, period, pit_date) → PIT 视图
- get_factor(factor_id, dates) → 因子值
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Protocol, runtime_checkable

import pandas as pd
from psycopg.connection import Connection

from quant.data.adjust import AdjustmentEngine
from quant.data.events import load_events
from quant.data.store import read_daily


@runtime_checkable
class QueryAdapter(Protocol):
    """查询适配器协议：全系统唯一读库入口。"""

    def get_price(
        self,
        symbols: list[str],
        start: date,
        end: date,
        adjust: str = "qfq",
    ) -> pd.DataFrame:
        """获取价格数据（支持 qfq/hfq/raw）。"""
        ...

    def get_financial(
        self,
        symbol: str,
        period: str,
        pit_date: date,
    ) -> pd.DataFrame:
        """获取财务数据（PIT 视图）。"""
        ...

    def get_factor(
        self,
        factor_id: str,
        dates: list[date],
    ) -> pd.DataFrame:
        """获取因子值。"""
        ...


class LocalQueryAdapter:
    """本地查询适配器：PG + Parquet 实现。"""

    def __init__(
        self,
        conn: Connection,
        data_dir: Path,
        engine: AdjustmentEngine | None = None,
    ) -> None:
        self.conn = conn
        self.data_dir = data_dir
        self._engine = engine
        self._events_cache: dict[str, list] | None = None

    @property
    def engine(self) -> AdjustmentEngine:
        """延迟初始化复权引擎（需要时从 DB 加载事件）。"""
        if self._engine is None:
            events = load_events(self.conn)
            self._engine = AdjustmentEngine(events)
        return self._engine

    def get_price(
        self,
        symbols: list[str],
        start: date,
        end: date,
        adjust: str = "qfq",
    ) -> pd.DataFrame:
        """获取价格数据。

        adjust: 'raw'（不复权）/ 'qfq'（前复权）/ 'hfq'（后复权）
        """
        if adjust not in ("raw", "qfq", "hfq"):
            raise ValueError(f"adjust 参数必须为 raw/qfq/hfq，收到: {adjust}")

        frames = []
        for symbol in symbols:
            raw = read_daily(self.data_dir, symbol)
            if raw is None or raw.empty:
                continue

            # 按日期过滤
            raw = raw[(raw["date"] >= start) & (raw["date"] <= end)].copy()
            if raw.empty:
                continue

            if adjust == "raw":
                raw["symbol"] = symbol
                frames.append(raw)
            elif adjust == "qfq":
                qfq = self.engine.calculate_qfq(symbol, raw)  # type: ignore[arg-type]
                qfq["symbol"] = symbol
                frames.append(qfq)
            elif adjust == "hfq":
                hfq = self.engine.calculate_hfq(symbol, raw)  # type: ignore[arg-type]
                hfq["symbol"] = symbol
                frames.append(hfq)

        if not frames:
            return pd.DataFrame()

        result = pd.concat(frames, ignore_index=True)
        return result.sort_values(["symbol", "date"]).reset_index(drop=True)

    def get_financial(
        self,
        symbol: str,
        period: str,
        pit_date: date,
    ) -> pd.DataFrame:
        """获取财务数据（PIT 视图）。

        返回 pit_date 当日可见的最新一版财报。
        """
        from quant.data.financial import get_financial_pit

        report = get_financial_pit(self.conn, symbol, pit_date, report_period=period)
        if report is None:
            return pd.DataFrame()

        return pd.DataFrame(
            [
                {
                    "symbol": report.symbol,
                    "report_period": report.report_period,
                    "announce_date": report.announce_date,
                    "avail_date": report.avail_date,
                    "revenue": report.revenue,
                    "net_profit": report.net_profit,
                    "total_assets": report.total_assets,
                    "total_liab": report.total_liab,
                    "roe": report.roe,
                    "yoy_profit": report.yoy_profit,
                    "is_audited": report.is_audited,
                    "source": report.source,
                }
            ]
        )

    def get_factor(
        self,
        factor_id: str,
        dates: list[date],
    ) -> pd.DataFrame:
        """读取因子值，长表：factor / date / symbol / value。

        factor_id 接受因子名（data/factors/ 目录名）或注册表数字 id。
        未落库的因子直接报错——静默返回空表会让策略无声无息地不出信号。
        """
        from quant.factor.registry import get_factor_spec
        from quant.factor.storage import load_factor_values

        if not dates:
            return pd.DataFrame(columns=pd.Index(["factor", "date", "symbol", "value"]))

        name = str(factor_id)
        if name.isdigit():
            spec = get_factor_spec(self.conn, int(name))
            if spec is None:
                raise KeyError(f"因子 id {name} 未在 factor 注册表中")
            name = spec.name

        wide = load_factor_values(self.data_dir, name, start=min(dates), end=max(dates))
        if wide.empty:
            raise KeyError(f"因子 {name} 在 {self.data_dir}/factors/ 下无存储值")

        wide.index = pd.to_datetime(wide.index).date
        wide = wide.reindex(sorted(set(dates))).dropna(how="all")
        if wide.empty:
            return pd.DataFrame(columns=pd.Index(["factor", "date", "symbol", "value"]))

        long = wide.stack().rename("value").reset_index()
        long.columns = ["date", "symbol", "value"]
        long.insert(0, "factor", name)
        return long.sort_values(["date", "symbol"]).reset_index(drop=True)


class BatchQueryAdapter:
    """批量查询适配器：DuckDB/Polars 实现，优化全市场批量读取性能。"""

    def __init__(
        self,
        conn: Connection,
        data_dir: Path,
        engine: AdjustmentEngine | None = None,
    ) -> None:
        self.conn = conn
        self.data_dir = data_dir
        self._engine = engine

    @property
    def engine(self) -> AdjustmentEngine:
        if self._engine is None:
            events = load_events(self.conn)
            self._engine = AdjustmentEngine(events)
        return self._engine

    def get_price_batch(
        self,
        start: date,
        end: date,
        adjust: str = "qfq",
    ) -> pd.DataFrame:
        """全市场批量读取（优化性能）。

        使用 DuckDB 直接查询 Parquet 文件，避免逐文件读取。
        """
        try:
            import duckdb
        except ImportError as err:
            raise RuntimeError("批量查询需要安装 duckdb: pip install duckdb") from err

        parquet_pattern = str(self.data_dir / "daily" / "year=*" / "symbol=*.parquet")

        conn = duckdb.connect()
        try:
            query = f"""
                SELECT
                    REPLACE(REPLACE(filename, 'symbol=', ''), '.parquet', '') as symbol,
                    *
                FROM read_parquet('{parquet_pattern}', hive_partitioning=true)
                WHERE date >= '{start}' AND date <= '{end}'
                ORDER BY symbol, date
            """
            df = conn.execute(query).fetchdf()
        finally:
            conn.close()

        if df.empty:
            return df

        if adjust == "raw":
            return df

        # 对每只股票应用复权
        frames = []
        for symbol, group in df.groupby("symbol"):
            symbol_str = str(symbol)
            if adjust == "qfq":
                adjusted = self.engine.calculate_qfq(symbol_str, group)  # type: ignore[arg-type]
            elif adjust == "hfq":
                adjusted = self.engine.calculate_hfq(symbol_str, group)  # type: ignore[arg-type]
            else:
                raise ValueError(f"adjust 参数必须为 raw/qfq/hfq，收到: {adjust}")
            frames.append(adjusted)

        return pd.concat(frames, ignore_index=True)
