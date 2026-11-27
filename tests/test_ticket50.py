"""票 50 测试：报备材料字段、脱敏、P5 演练与 CLI dry-run。"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from quant.trading import filing
from quant.trading.compliance import (
    CODE_CANCEL_RATIO,
    CODE_CANCEL_WINDOW,
    CODE_LIMIT_UP_CANCEL,
    CODE_PULL_PRESS,
    CODE_UNFILLED_CANCEL,
    CODE_WASH_TRADE,
)
from quant.trading.filing import (
    PLACEHOLDER,
    REDACTED,
    ContactInfo,
    FundsInfo,
    ServerInfo,
    StrategyProfile,
    build_filing_material,
    export_materials,
    mask_account,
    mask_email,
    mask_name,
    mask_phone,
    missing_material_fields,
    redact_text,
    run_drills,
    sanitize,
)
from quant.trading.live import GatewayUnavailable
from scripts import p5_drill

FIXED = datetime(2026, 10, 30, 11, 0, tzinfo=UTC)
RAW_ACCOUNT = "9876543210"
RAW_PHONE = "13800138000"
RAW_EMAIL = "zhangsan@example.com"
RAW_SECRET = "sk-topsecret-123"


def clock() -> datetime:
    return FIXED


def strategy() -> StrategyProfile:
    return StrategyProfile(
        name="quant-ant 多因子策略",
        version="0.1.0",
        max_order_rate_per_second=1,
        max_daily_orders=100,
    )


def material():
    return build_filing_material(
        strategy(),
        server=ServerInfo.from_raw(
            host="research-server",
            location="境内",
            os_name="Linux 6.6",
            python_version="3.12.15",
            broker="示例券商",
            gateway="QMT",
            account_id=RAW_ACCOUNT,
        ),
        funds=FundsInfo(scale="50 万元", source="自有资金", leverage="无"),
        contacts=ContactInfo("张三", RAW_PHONE, RAW_EMAIL),
        created_at=FIXED,
        notes=(f"token={RAW_SECRET}", "密码: hunter2"),
    )


# --------------------------------------------------------------------------- 材料字段


def test_material_contains_all_required_sections() -> None:
    payload = material().to_dict()
    assert set(payload) == {
        "generated_at",
        "disclaimer",
        "strategy",
        "server",
        "funds",
        "risk",
        "contacts",
        "notes",
    }
    assert payload["strategy"]["name"] == "quant-ant 多因子策略"
    assert payload["strategy"]["version"] == "0.1.0"
    assert payload["server"]["account_masked"] == "98******10"
    assert payload["risk"]["validation_order_cap"] == 10000.0
    assert payload["risk"]["cancel_ratio_red_line"] == 0.5
    assert "09:20–09:25" in payload["risk"]["no_cancel_windows"]
    assert missing_material_fields(material()) == ()


def test_material_markdown_sections() -> None:
    markdown = material().render_markdown()
    for title in (
        "策略与软件",
        "账户与服务器",
        "资金信息",
        "风控参数",
        "联络信息",
        "提交说明",
    ):
        assert title in markdown
    assert "98******10" in markdown
    assert "10000 元" in markdown


def test_material_json_is_serializable_and_redacted() -> None:
    payload = material().to_dict()
    text = json.dumps(payload, ensure_ascii=False)
    for raw in (RAW_ACCOUNT, RAW_PHONE, RAW_EMAIL, RAW_SECRET, "hunter2", "张三"):
        assert raw not in text
    assert "98******10" in text
    assert "138****8000" in text
    assert "z***@example.com" in text
    assert f"token={REDACTED}" in text


def test_missing_fields_detected() -> None:
    broken = build_filing_material(
        strategy(),
        server=ServerInfo.from_raw(
            host="",
            location="",
            os_name="",
            python_version="",
            broker="",
            gateway="",
        ),
        contacts=ContactInfo("", "", ""),
    )
    missing = missing_material_fields(broken)
    assert "服务器地址" in missing
    assert "联系人" in missing
    assert "联系电话" in missing


def test_default_contact_template_is_not_mangled() -> None:
    item = build_filing_material(
        strategy(),
        server=ServerInfo.from_raw(
            host="host",
            location="境内",
            os_name="Linux",
            python_version="3.12",
            broker="券商",
            gateway="QMT",
        ),
        created_at=FIXED,
    )
    assert item.contacts.name == PLACEHOLDER
    assert item.contacts.phone == PLACEHOLDER
    assert item.contacts.email == PLACEHOLDER
    assert item.server.account_masked == PLACEHOLDER


# --------------------------------------------------------------------------- 脱敏


def test_mask_helpers() -> None:
    assert mask_account("12345678") == "12****78"
    assert mask_account("123") == "***"
    assert mask_account(None) == PLACEHOLDER
    assert mask_account(PLACEHOLDER) == PLACEHOLDER
    assert mask_phone("13800138000") == "138****8000"
    assert mask_email("zhangsan@example.com") == "z***@example.com"
    assert mask_name("张三") == "张*"
    assert mask_name("李") == "*"


def test_redact_text_hides_secrets_and_ids() -> None:
    text = (
        "password=hunter2 token: abc123 密码：topsecret "
        "手机 13800138000 邮箱 a@b.com 证件 11010519491231002X"
    )
    cleaned = redact_text(text)
    for raw in ("hunter2", "abc123", "topsecret", "13800138000", "a@b.com", "11010519491231002X"):
        assert raw not in cleaned
    assert cleaned.count(REDACTED) == 3


def test_sanitize_mapping_recursively() -> None:
    cleaned = sanitize(
        {
            "password": "hunter2",
            "account_id": RAW_ACCOUNT,
            "phone": RAW_PHONE,
            "email": RAW_EMAIL,
            "nested": {"token": RAW_SECRET, "note": "密码: hunter2"},
            "list": [{"secret": "abc"}],
        }
    )
    assert cleaned["password"] == REDACTED
    assert cleaned["account_id"] == "98******10"
    assert cleaned["phone"] == "138****8000"
    assert cleaned["email"] == "z***@example.com"
    assert cleaned["nested"]["token"] == REDACTED
    assert cleaned["nested"]["note"] == "密码=[REDACTED]"
    assert cleaned["list"][0]["secret"] == REDACTED
    dumped = json.dumps(cleaned, ensure_ascii=False)
    for raw in ("hunter2", RAW_ACCOUNT, RAW_PHONE, RAW_EMAIL, RAW_SECRET):
        assert raw not in dumped


# --------------------------------------------------------------------------- 策略与风控


def test_strategy_validation_and_high_frequency_boundary() -> None:
    with pytest.raises(ValueError):
        StrategyProfile(name="", version="1")
    with pytest.raises(ValueError):
        StrategyProfile(name="x", version="")
    with pytest.raises(ValueError):
        StrategyProfile(name="x", version="1", max_order_rate_per_second=0)
    assert not StrategyProfile("x", "1", max_order_rate_per_second=299).high_frequency
    assert StrategyProfile("x", "1", max_order_rate_per_second=300).high_frequency
    assert not StrategyProfile("x", "1", max_daily_orders=19_999).high_frequency
    assert StrategyProfile("x", "1", max_daily_orders=20_000).high_frequency


def test_risk_parameters_use_code_defaults() -> None:
    from quant.trading.filing import RiskParameters

    risk = RiskParameters.from_defaults()
    assert risk.cancel_ratio_red_line == 0.5
    assert risk.validation_order_cap == 10000.0
    assert risk.kill_switch_drawdown == 0.02
    assert risk.no_cancel_windows == ("09:20–09:25", "14:57–15:00")


# --------------------------------------------------------------------------- 演练


def test_drills_pass_and_cover_all_six_red_lines() -> None:
    report = run_drills(strategy(), clock=clock)
    assert report.passed is True
    assert [step.name for step in report.steps] == [
        "kill_switch_manual",
        "gateway_disconnect",
        "red_line_reject",
    ]
    assert [event.phase for event in report.timeline] == [
        "start",
        "kill_switch_manual",
        "gateway_disconnect",
        "red_line_reject",
        "finish",
    ]
    observed = set(report.steps[2].evidence["observed"])
    assert observed == {
        CODE_CANCEL_WINDOW,
        CODE_CANCEL_RATIO,
        CODE_LIMIT_UP_CANCEL,
        CODE_UNFILLED_CANCEL,
        CODE_PULL_PRESS,
        CODE_WASH_TRADE,
    }
    assert report.started_at == FIXED
    assert report.finished_at == FIXED
    assert report.dry_run is True


def test_drill_report_markdown_contains_timeline_and_results() -> None:
    markdown = run_drills(strategy(), clock=clock).render_markdown()
    assert "# P5 演练报告" in markdown
    assert "时间线" in markdown
    assert "手动 Kill Switch" in markdown
    assert "网关断线/暂停" in markdown
    assert "六类红线拒绝" in markdown
    assert "总体：通过" in markdown
    assert "| 2026-10-30" in markdown


def test_drill_failure_is_captured_in_report(monkeypatch) -> None:
    class BrokenGuarded:
        def __init__(self, gateway, kill_switch) -> None:
            self.gateway = gateway
            self.kill_switch = kill_switch

        def submit(self, order):
            return order

        def heartbeat(self) -> bool:
            return True

    monkeypatch.setattr(filing, "GuardedGateway", BrokenGuarded)
    report = run_drills(strategy(), clock=clock)
    assert report.passed is False
    assert [step.passed for step in report.steps] == [False, False, True]
    markdown = report.render_markdown()
    assert "总体：失败（1/3）" in markdown
    assert "[失败] 手动 Kill Switch" in markdown


# --------------------------------------------------------------------------- 导出与 CLI


def test_export_writes_four_redacted_files(tmp_path) -> None:
    report = run_drills(strategy(), clock=clock)
    paths = export_materials(material(), report, tmp_path / "p5")
    assert len(paths) == 4
    combined = "\n".join(path.read_text(encoding="utf-8") for path in paths.values())
    for raw in (RAW_ACCOUNT, RAW_PHONE, RAW_EMAIL, RAW_SECRET, "hunter2"):
        assert raw not in combined
    assert "# 程序化交易报备材料（脱敏版）" in paths["filing_markdown"].read_text(encoding="utf-8")
    assert "# P5 演练报告" in paths["report_markdown"].read_text(encoding="utf-8")
    payload = json.loads(paths["filing_json"].read_text(encoding="utf-8"))
    assert payload["server"]["account_masked"] == "98******10"


def test_cli_default_dry_run_does_not_connect(monkeypatch, tmp_path, capsys) -> None:
    def forbidden(self) -> None:
        raise AssertionError("dry-run 不应连接网关")

    monkeypatch.setattr(p5_drill.QmtGateway, "connect", forbidden)
    code = p5_drill.main(
        [
            "--strategy",
            "CLI 策略",
            "--version",
            "9.9.9",
            "--account-id",
            RAW_ACCOUNT,
            "--contact-phone",
            RAW_PHONE,
            "--contact-email",
            RAW_EMAIL,
            "--note",
            f"token={RAW_SECRET}",
            "--out-dir",
            str(tmp_path / "cli"),
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "dry-run" in captured.err
    assert "演练：通过" in captured.err
    combined = "\n".join(path.read_text(encoding="utf-8") for path in (tmp_path / "cli").iterdir())
    for raw in (RAW_ACCOUNT, RAW_PHONE, RAW_EMAIL, RAW_SECRET):
        assert raw not in combined
    assert "CLI 策略" in combined


def test_cli_live_without_sdk_exits_2(monkeypatch, capsys) -> None:
    def unavailable(self) -> None:
        raise GatewayUnavailable("QMT", "缺少 SDK xtquant.xttrader", prerequisites="安装 xtquant")

    monkeypatch.setattr(p5_drill.QmtGateway, "connect", unavailable)
    code = p5_drill.main(["--strategy", "CLI 策略", "--live"])
    captured = capsys.readouterr()
    assert code == 2
    assert "前置条件" in captured.err
    assert "安装 xtquant" in captured.err


def test_cli_high_frequency_warning(capsys) -> None:
    code = p5_drill.main(["--strategy", "CLI 策略", "--max-rate", "300", "--json"])
    captured = capsys.readouterr()
    assert code == 0
    assert "高频档位" in captured.err
    payload = json.loads(captured.out)
    assert payload["material"]["strategy"]["high_frequency"] is True
    assert payload["report"]["passed"] is True
