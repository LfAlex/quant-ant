"""票 04 测试：baostock 适配器、主备编排、交叉校验、多进程。"""

from __future__ import annotations

import json
from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.baostock_adapter import (
    BaostockAdapter,
    _from_baostock_symbol,
    _normalize_daily,
    _to_baostock_symbol,
)
from quant.data.ingestion.base import SourceBanned, call_with_backoff
from quant.data.ingestion.cross_validation import (
    PRICE_THRESHOLD,
    TURNOVER_UNIT_RATIO,
    VOLUME_THRESHOLD,
    cross_validate_symbol,
)
from quant.data.ingestion.orchestrator import SourceOrchestrator


def _daily_frame(
    *,
    close: float = 103.0,
    volume: int = 10000,
    turnover_rate: float = 0.0155,
) -> pd.DataFrame:
    """双源对账用的最小日线：字段必须与适配器真实输出同列，否则对不到。"""
    return pd.DataFrame(
        {
            "date": [date(2024, 10, 8)],
            "open": [100.0],
            "high": [105.0],
            "low": [99.0],
            "close": [close],
            "volume": [volume],
            "amount": [1e9],
            "turnover_rate": [turnover_rate],
        }
    )


def _baostock_daily_frame(rows: list[tuple]) -> pd.DataFrame:
    """构造 baostock 原始返回格式。"""
    return pd.DataFrame(
        rows,
        columns=pd.Index(
            [
                "date",
                "code",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "amount",
                "turn",
                "pctChg",
                "tradestatus",
                "isST",
            ]
        ),
    )


def test_baostock_symbol_conversion():
    assert _to_baostock_symbol("600519.SH") == "sh.600519"
    assert _to_baostock_symbol("000001.SZ") == "sz.000001"
    assert _from_baostock_symbol("sh.600519") == "600519.SH"
    assert _from_baostock_symbol("sz.000001") == "000001.SZ"


def test_baostock_normalize_daily():
    raw = _baostock_daily_frame(
        [
            (
                "2024-10-08",
                "sh.600519",
                "1910.0",
                "1910.0",
                "1680.18",
                "1723.0",
                "19470947",
                "35114075007.04",
                "1.55",
                "-1.43",
                "1",
                "0",
            ),
            (
                "2024-10-09",
                "sh.600519",
                "1700.0",
                "1700.0",
                "1590.0",
                "1595.15",
                "12019684",
                "19708432734.0",
                "0.9568",
                "-7.42",
                "1",
                "0",
            ),
        ]
    )
    out = _normalize_daily(raw, "600519.SH")

    assert list(out.columns) == [
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "turnover_rate",
        "amplitude",
        "pct_change",
        "change",
        "tradestatus",
        "isST",
    ]
    assert len(out) == 2
    assert out["volume"].tolist() == [194709, 120197]  # 股→手
    # 票 56：baostock `turn` 是百分比，入库口径是小数——不换算就会和 AkShare 差 100 倍
    assert out["turnover_rate"].tolist() == [pytest.approx(0.0155), pytest.approx(0.009568)]
    assert out["tradestatus"].tolist() == [1, 1]
    assert out["isST"].tolist() == [0, 0]
    assert out.loc[0, "amplitude"] == 0.0  # 首日
    assert out.loc[0, "pct_change"] == 0.0


def test_baostock_normalize_empty():
    raw = pd.DataFrame(
        columns=pd.Index(
            [
                "date",
                "code",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "amount",
                "turn",
                "pctChg",
                "tradestatus",
                "isST",
            ]
        )
    )
    out = _normalize_daily(raw, "600519.SH")
    assert out.empty
    assert "tradestatus" in out.columns
    assert "isST" in out.columns


def test_orchestrator_primary_success(tmp_path):
    """主源成功时不切换。"""
    mock_primary = MagicMock(spec=AkShareAdapter)
    mock_primary.fetch_daily.return_value = pd.DataFrame(
        {
            "date": [date(2024, 10, 8)],
            "open": [100.0],
            "high": [105.0],
            "low": [99.0],
            "close": [103.0],
            "volume": [10000],
            "amount": [1e9],
        }
    )
    mock_fallback = MagicMock(spec=BaostockAdapter)

    orch = SourceOrchestrator(mock_primary, mock_fallback, log_dir=tmp_path)
    df, source = orch.fetch_daily("600519.SH", date(2024, 10, 8), date(2024, 10, 8))

    assert source == "akshare"
    assert len(df) == 1
    mock_fallback.fetch_daily.assert_not_called()
    assert not (tmp_path / "source_switches.jsonl").exists()


def test_orchestrator_fallback_on_primary_failure(tmp_path):
    """主源失败自动切换补源，记录切换日志。"""
    mock_primary = MagicMock(spec=AkShareAdapter)
    mock_primary.fetch_daily.side_effect = ConnectionError("network error")

    mock_fallback = MagicMock(spec=BaostockAdapter)
    mock_fallback.fetch_daily.return_value = pd.DataFrame(
        {
            "date": [date(2024, 10, 8)],
            "open": [100.0],
            "high": [105.0],
            "low": [99.0],
            "close": [103.0],
            "volume": [10000],
            "amount": [1e9],
        }
    )
    mock_fallback.logout = MagicMock()

    orch = SourceOrchestrator(mock_primary, mock_fallback, log_dir=tmp_path)
    df, source = orch.fetch_daily("600519.SH", date(2024, 10, 8), date(2024, 10, 8))

    assert source == "baostock"
    assert len(df) == 1

    switch_log = tmp_path / "source_switches.jsonl"
    assert switch_log.exists()
    entries = [json.loads(line) for line in switch_log.read_text().strip().split("\n")]
    assert len(entries) == 1
    assert entries[0]["from"] == "akshare"
    assert entries[0]["to"] == "baostock"
    assert "network error" in entries[0]["reason"]


def test_orchestrator_both_fail(tmp_path):
    """双源均失败时抛出异常。"""
    mock_primary = MagicMock(spec=AkShareAdapter)
    mock_primary.fetch_daily.side_effect = ConnectionError("primary down")

    mock_fallback = MagicMock(spec=BaostockAdapter)
    mock_fallback.fetch_daily.side_effect = TimeoutError("fallback timeout")
    mock_fallback.logout = MagicMock()

    orch = SourceOrchestrator(mock_primary, mock_fallback, log_dir=tmp_path)
    with pytest.raises(RuntimeError, match="双源均失败"):
        orch.fetch_daily("600519.SH", date(2024, 10, 8), date(2024, 10, 8))

    switch_log = tmp_path / "source_switches.jsonl"
    entries = [json.loads(line) for line in switch_log.read_text().strip().split("\n")]
    assert len(entries) == 2
    assert entries[1]["to"] == "failed"


def test_cross_validation_no_discrepancy():
    """双源数据一致时无差异。"""
    df_identical = _daily_frame(turnover_rate=0.0155)

    mock_primary = MagicMock(spec=AkShareAdapter)
    mock_primary.fetch_daily.return_value = df_identical.copy()

    mock_fallback = MagicMock(spec=BaostockAdapter)
    mock_fallback.fetch_daily.return_value = df_identical.copy()
    mock_fallback.logout = MagicMock()

    discrepancies = cross_validate_symbol(
        "600519.SH", [date(2024, 10, 8)], mock_primary, mock_fallback
    )
    assert discrepancies == []


def test_cross_validation_price_discrepancy():
    """价格差异 >0.5% 触发审核。"""
    df_primary = _daily_frame(close=103.0)
    df_fallback = _daily_frame(close=101.0)  # close 差异 ~2%

    mock_primary = MagicMock(spec=AkShareAdapter)
    mock_primary.fetch_daily.return_value = df_primary

    mock_fallback = MagicMock(spec=BaostockAdapter)
    mock_fallback.fetch_daily.return_value = df_fallback
    mock_fallback.logout = MagicMock()

    discrepancies = cross_validate_symbol(
        "600519.SH", [date(2024, 10, 8)], mock_primary, mock_fallback
    )
    assert len(discrepancies) == 1
    assert discrepancies[0]["field"] == "close"
    assert discrepancies[0]["diff_pct"] > PRICE_THRESHOLD * 100


def test_cross_validation_volume_discrepancy():
    """成交量差异 >5% 触发审核。"""
    df_primary = _daily_frame(volume=10000)
    df_fallback = _daily_frame(volume=12000)  # 差异 20%

    mock_primary = MagicMock(spec=AkShareAdapter)
    mock_primary.fetch_daily.return_value = df_primary

    mock_fallback = MagicMock(spec=BaostockAdapter)
    mock_fallback.fetch_daily.return_value = df_fallback
    mock_fallback.logout = MagicMock()

    discrepancies = cross_validate_symbol(
        "600519.SH", [date(2024, 10, 8)], mock_primary, mock_fallback
    )
    assert len(discrepancies) == 1
    assert discrepancies[0]["field"] == "volume"
    assert discrepancies[0]["diff_pct"] > VOLUME_THRESHOLD * 100


def test_cross_validation_turnover_unit_drift_trips():
    """票 56：换手率差 100 倍=单位破了，必须进审核队列。"""
    df_primary = _daily_frame(turnover_rate=0.0155)
    df_fallback = _daily_frame(turnover_rate=1.55)  # 百分比口径，未 ÷100

    mock_primary = MagicMock(spec=AkShareAdapter)
    mock_primary.fetch_daily.return_value = df_primary

    mock_fallback = MagicMock(spec=BaostockAdapter)
    mock_fallback.fetch_daily.return_value = df_fallback
    mock_fallback.logout = MagicMock()

    discrepancies = cross_validate_symbol(
        "600519.SH", [date(2024, 10, 8)], mock_primary, mock_fallback
    )
    assert [x["field"] for x in discrepancies] == ["turnover_rate"]
    assert discrepancies[0]["diff_pct"] > (TURNOVER_UNIT_RATIO - 1) * 100


def test_cross_validation_turnover_denominator_gap_tolerated():
    """两源分母本就不同（流通股本 vs 总股本），2~3 倍差不能报成单位漂移。"""
    df_primary = _daily_frame(turnover_rate=0.0155)
    df_fallback = _daily_frame(turnover_rate=0.0052)  # ~3×

    mock_primary = MagicMock(spec=AkShareAdapter)
    mock_primary.fetch_daily.return_value = df_primary

    mock_fallback = MagicMock(spec=BaostockAdapter)
    mock_fallback.fetch_daily.return_value = df_fallback
    mock_fallback.logout = MagicMock()

    assert (
        cross_validate_symbol("600519.SH", [date(2024, 10, 8)], mock_primary, mock_fallback) == []
    )


def test_cross_validation_report_writes_to_disk(tmp_path):
    """对账报告落盘。"""
    from quant.data.ingestion.cross_validation import run_cross_validation

    df_primary = _daily_frame(close=103.0)
    df_fallback = _daily_frame(close=101.0)

    with (
        patch("quant.data.ingestion.cross_validation.AkShareAdapter") as MockPrimary,
        patch("quant.data.ingestion.cross_validation.BaostockAdapter") as MockFallback,
    ):
        mock_p = MagicMock()
        mock_p.fetch_daily.return_value = df_primary
        MockPrimary.return_value = mock_p

        mock_f = MagicMock()
        mock_f.fetch_daily.return_value = df_fallback
        MockFallback.return_value = mock_f

        report = run_cross_validation(["600519.SH"], [date(2024, 10, 8)], log_dir=tmp_path)

    assert len(report) == 1
    report_path = tmp_path / "cross_validation_report.jsonl"
    assert report_path.exists()
    entries = [json.loads(line) for line in report_path.read_text().strip().split("\n")]
    assert len(entries) == 1
    assert entries[0]["symbol"] == "600519.SH"
    assert entries[0]["field"] == "close"


def test_baostock_adapter_implements_protocol():
    """baostock 适配器实现 IngestionAdapter 协议。"""
    from quant.data.ingestion.base import IngestionAdapter

    adapter = BaostockAdapter(min_interval=0.0)
    assert isinstance(adapter, IngestionAdapter)


def test_baostock_blacklist_raises_source_banned():
    """10001011「黑名单用户」抛 SourceBanned：重试只会延长封禁。"""
    adapter = BaostockAdapter(min_interval=0.0)
    with patch("quant.data.ingestion.baostock_adapter.bs.login") as login:
        login.return_value = MagicMock(
            error_code="10001011", error_msg="黑名单用户，请与管理员联系"
        )
        with pytest.raises(SourceBanned, match="黑名单"):
            adapter.fetch_daily("600001.SH", date(2015, 1, 1), date(2015, 2, 1))


def test_baostock_plain_login_error_is_not_source_banned():
    """其他登录错误仍是普通 RuntimeError，不能被当成封禁。"""
    adapter = BaostockAdapter(min_interval=0.0)
    with patch("quant.data.ingestion.baostock_adapter.bs.login") as login:
        login.return_value = MagicMock(error_code="10002007", error_msg="用户密码错误")
        with pytest.raises(RuntimeError) as excinfo:
            adapter.fetch_daily("600001.SH", date(2015, 1, 1), date(2015, 2, 1))
    assert not isinstance(excinfo.value, SourceBanned)


def test_call_with_backoff_does_not_retry_source_banned():
    calls: list[int] = []

    def banned() -> str:
        calls.append(1)
        raise SourceBanned("baostock 被封禁")

    with pytest.raises(SourceBanned):
        call_with_backoff(banned, attempts=4, base_delay=0.0, max_delay=0.0)
    assert len(calls) == 1


def test_baostock_ban_latch_stops_paying_login_latency():
    """封禁命中一次后，本进程该源不再发起登录：逐票重试只会空耗整夜。"""
    adapter = BaostockAdapter(min_interval=0.0)
    with patch("quant.data.ingestion.baostock_adapter.bs.login") as login:
        login.return_value = MagicMock(
            error_code="10001011", error_msg="黑名单用户，请与管理员联系"
        )
        for _ in range(3):
            with pytest.raises(SourceBanned):
                adapter.fetch_daily("600001.SH", date(2015, 1, 1), date(2015, 2, 1))
        assert login.call_count == 1
    assert adapter.banned is not None and "10001011" in adapter.banned
    with pytest.raises(SourceBanned, match="已判定封禁"):
        adapter.fetch_valuation("600001.SH", date(2015, 1, 1), date(2015, 2, 1))


@pytest.fixture
def credential_env(monkeypatch):
    # 真 .env 里可能已有凭证：测试必须与它隔离，否则"匿名"用例会被文件里的账号污染
    from quant.core import config

    monkeypatch.setenv("QUANT_DATABASE_URL", "postgresql://quant:pw@localhost:5432/quant")
    monkeypatch.delenv("QUANT_BAOSTOCK_USER_ID", raising=False)
    monkeypatch.delenv("QUANT_BAOSTOCK_PASSWORD", raising=False)
    monkeypatch.setattr(
        "quant.data.ingestion.baostock_adapter.get_settings",
        lambda: config.Settings(_env_file=None),
    )
    yield monkeypatch


def test_baostock_login_uses_configured_credentials(credential_env):
    """配置了注册账号就用它登录，不再走匿名共享身份。"""
    credential_env.setenv("QUANT_BAOSTOCK_USER_ID", "testuser")
    credential_env.setenv("QUANT_BAOSTOCK_PASSWORD", "Test@12345")
    adapter = BaostockAdapter(min_interval=0.0)
    with patch("quant.data.ingestion.baostock_adapter.bs.login") as login:
        login.return_value = MagicMock(error_code="0", error_msg="")
        adapter._ensure_login()
    login.assert_called_once_with(user_id="testuser", password="Test@12345")


def test_baostock_login_anonymous_without_credentials(credential_env):
    """未配置凭证保持匿名登录原行为。"""
    adapter = BaostockAdapter(min_interval=0.0)
    with patch("quant.data.ingestion.baostock_adapter.bs.login") as login:
        login.return_value = MagicMock(error_code="0", error_msg="")
        adapter._ensure_login()
    login.assert_called_once_with()


def test_baostock_constructor_credentials_override_env(credential_env):
    credential_env.setenv("QUANT_BAOSTOCK_USER_ID", "envuser")
    credential_env.setenv("QUANT_BAOSTOCK_PASSWORD", "Env@12345")
    adapter = BaostockAdapter(min_interval=0.0, user_id="ctoruser", password="Ctor@12345")
    with patch("quant.data.ingestion.baostock_adapter.bs.login") as login:
        login.return_value = MagicMock(error_code="0", error_msg="")
        adapter._ensure_login()
    login.assert_called_once_with(user_id="ctoruser", password="Ctor@12345")


def test_baostock_non_ban_error_does_not_latch():
    """瞬时/账号密码类错误不能封死整个进程余下的补源机会。"""
    adapter = BaostockAdapter(min_interval=0.0)
    with patch("quant.data.ingestion.baostock_adapter.bs.login") as login:
        login.return_value = MagicMock(error_code="10002007", error_msg="用户密码错误")
        with pytest.raises(RuntimeError):
            adapter.fetch_daily("600001.SH", date(2015, 1, 1), date(2015, 2, 1))
        assert adapter.banned is None
        with pytest.raises(RuntimeError):
            adapter.fetch_daily("600001.SH", date(2015, 1, 1), date(2015, 2, 1))
        assert login.call_count == 2


class _FakeOrchestrator:
    """固定返回的双源编排替身：按 symbol 决定成功 / 空 / 抛错。"""

    def __init__(self, frames: dict, errors: tuple[str, ...] = ()) -> None:
        self.frames = frames
        self.errors = errors
        self.closed = False

    def fetch_daily(self, symbol: str, start: date, end: date):
        if symbol in self.errors:
            raise RuntimeError(f"{symbol} 双源均失败")
        return self.frames.get(symbol, pd.DataFrame(columns=["date"])), "akshare"

    def close(self) -> None:
        self.closed = True


def _frame(days: int) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.date_range("2026-10-01", periods=days, freq="D").date,
            "close": [10.0] * days,
        }
    )


def test_sync_symbols_parallel_classifies_outcomes(tmp_path):
    from quant.data.ingestion.daily_sync import sync_symbols_parallel

    orch = _FakeOrchestrator(
        {"600001.SH": _frame(3), "600002.SH": _frame(3)}, errors=("600003.SH",)
    )
    summary = sync_symbols_parallel(
        tmp_path,
        ["600001.SH", "600002.SH", "600003.SH", "600004.SH"],
        date(2026, 10, 1),
        date(2026, 10, 31),
        workers=1,
        log_dir=tmp_path / "logs",
        orchestrator=orch,
    )

    assert summary.ok == 2
    assert summary.empty == 1  # 600004.SH 源返回空
    assert list(summary.failures) == ["600003.SH"]
    assert summary.written == 6
    assert orch.closed is True


def test_sync_symbols_parallel_reports_uptodate_without_refetch(tmp_path):
    from quant.data.ingestion.daily_sync import sync_symbols_parallel

    # 本地已覆盖到 end + overlap 之外：sync_symbol 直接返回 0，不触网。
    # 用会抛错的编排器证明「确实没再请求」。
    sync_symbols_parallel(
        tmp_path,
        ["600001.SH"],
        date(2026, 10, 1),
        date(2026, 10, 20),
        workers=1,
        log_dir=tmp_path / "logs",
        orchestrator=_FakeOrchestrator({"600001.SH": _frame(20)}),
    )
    summary = sync_symbols_parallel(
        tmp_path,
        ["600001.SH"],
        date(2026, 10, 1),
        date(2026, 10, 3),
        workers=1,
        log_dir=tmp_path / "logs",
        orchestrator=_FakeOrchestrator({}, errors=("600001.SH",)),
    )
    assert (summary.up_to_date, summary.ok, len(summary.failures)) == (1, 0, 0)


def test_pipeline_ingest_uses_parallel_sync(tmp_path):
    """主链路 ingest 走共享并行同步，单票失败只计入 failures 不中断全市场。"""
    from quant.data.ingestion.daily_sync import SyncSummary
    from quant.pipeline.backend import DefaultBackend
    from quant.pipeline.daily import PipelineContext, PipelineSettings

    summary = SyncSummary(written=5, ok=4, empty=1, failures={"600005.SH": "error: boom"})
    backend = DefaultBackend(
        MagicMock(), tmp_path, PipelineSettings(alt_data=False, daily_sync_workers=3)
    )
    ctx = PipelineContext(trade_date=date(2026, 10, 30), data_snapshot_date=date(2026, 10, 30))

    with (
        patch.object(
            DefaultBackend,
            "_trading_symbols",
            return_value=[MagicMock(symbol=f"60000{i}.SH") for i in range(1, 7)],
        ),
        patch("quant.pipeline.backend.sync_symbols_parallel", return_value=summary) as sync,
    ):
        detail = backend.ingest(ctx)

    assert sync.call_args.kwargs["workers"] == 3
    assert detail["failed"] == 1
    assert detail["ok"] == 4
    assert detail["symbols"] == 6
