"""程序化交易报备材料与 P5 演练（票 50）。

- 报备材料覆盖账户、资金、交易、软件、服务器、风控与联络七块，可导出
  Markdown/JSON。账户、手机、邮箱、证件号与密钥在进入材料时即脱敏，导出
  接口不接受关闭脱敏。
- 演练全部在本地仿真网关上执行：手动 Kill Switch、断线暂停、六类红线拒绝；
  不连接实盘、不产生真实委托。
- 真实报备提交是人工步骤，系统只生成材料与演练报告。
"""

from __future__ import annotations

import json
import platform
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant.matcher import Order, OrderSide
from quant.trading.compliance import (
    CANCEL_RATIO_LIMIT,
    CN_TZ,
    CODE_CANCEL_RATIO,
    CODE_CANCEL_WINDOW,
    CODE_LIMIT_UP_CANCEL,
    CODE_PULL_PRESS,
    CODE_UNFILLED_CANCEL,
    CODE_WASH_TRADE,
    NO_CANCEL_WINDOWS,
    ComplianceContext,
    ComplianceGate,
    ComplianceRejected,
    GuardedGateway,
    InMemoryAuditLog,
    KillSwitch,
    TradingHalted,
)
from quant.trading.gateway import GatewayStatus
from quant.trading.live import MAX_VALIDATION_ORDER_VALUE
from quant.trading.risk import RiskLimits

DEFAULT_STRATEGY_TYPE = "多因子选股"
DEFAULT_EXECUTION = "人工确认后程序下单（最小验证通道）"
DEFAULT_DEVELOPER = "个人投资者"
HIGH_FREQUENCY_RATE = 300
HIGH_FREQUENCY_DAILY_ORDERS = 20_000
PLACEHOLDER = "【待填写】"
REDACTED = "[REDACTED]"

DISCLAIMER = (
    "本材料由本地系统按当前配置生成，敏感字段已脱敏；"
    "真实报备须由投资者本人通过开户券商提交，系统不代为提交。"
)

_SECRET_KEYS = {
    "password",
    "passwd",
    "pwd",
    "token",
    "secret",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "webhook",
    "dingtalk_webhook",
}
_ACCOUNT_KEYS = {"account", "account_id", "account_no", "account_number", "资金账号"}
_PHONE_KEYS = {"phone", "mobile", "telephone", "手机号", "联系电话"}
_EMAIL_KEYS = {"email", "mail", "邮箱"}

_SECRET_RE = re.compile(
    r"(?i)(password|passwd|pwd|token|secret|api[_-]?key|access[_-]?key|private[_-]?key|"
    r"webhook|密码|口令|密钥|令牌)\s*[:=：]\s*([^\s,;，；]+)"
)
_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_ID_RE = re.compile(r"(?<!\d)(\d{17}[\dXx])(?!\d)")


# --------------------------------------------------------------------------- 脱敏


def _is_placeholder(value: str) -> bool:
    return not value.strip() or value.startswith("【")


def mask_account(value: str | None) -> str:
    """账户号保留前 2 后 2，中间全部替换。"""
    text = "" if value is None else str(value).strip()
    if not text:
        return PLACEHOLDER
    if _is_placeholder(text):
        return text
    if len(text) <= 4:
        return "*" * len(text)
    return f"{text[:2]}{'*' * (len(text) - 4)}{text[-2:]}"


def mask_phone(value: str | None) -> str:
    text = "" if value is None else str(value).strip()
    if not text:
        return ""
    if _is_placeholder(text):
        return text
    if len(text) == 11 and text.isdigit():
        return f"{text[:3]}****{text[-4:]}"
    return redact_text(text)


def mask_email(value: str | None) -> str:
    text = "" if value is None else str(value).strip()
    if not text:
        return ""
    if _is_placeholder(text):
        return text
    if "@" not in text:
        return redact_text(text)
    local, domain = text.split("@", 1)
    head = local[:1] if local else ""
    return f"{head}***@{domain}"


def mask_name(value: str | None) -> str:
    text = "" if value is None else str(value).strip()
    if not text:
        return ""
    if _is_placeholder(text):
        return text
    if len(text) <= 1:
        return "*"
    return f"{text[0]}{'*' * (len(text) - 1)}"


def redact_text(text: str) -> str:
    """对自由文本做兜底脱敏：密钥、证件号、手机、邮箱。"""
    value = _SECRET_RE.sub(lambda match: f"{match.group(1)}={REDACTED}", text)
    value = _ID_RE.sub(lambda match: mask_account(match.group(1)), value)
    value = _PHONE_RE.sub(lambda match: mask_phone(match.group(1)), value)
    return _EMAIL_RE.sub(lambda match: mask_email(match.group(0)), value)


def sanitize(value: Any, *, key: str | None = None) -> Any:
    """递归脱敏任意结构；敏感键直接替换为 `[REDACTED]`。"""
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for raw_key, raw_value in value.items():
            name = str(raw_key)
            lowered = name.lower()
            if lowered in _SECRET_KEYS:
                cleaned[name] = REDACTED
            elif lowered in _ACCOUNT_KEYS:
                cleaned[name] = mask_account(raw_value)
            elif lowered in _PHONE_KEYS:
                cleaned[name] = mask_phone(raw_value)
            elif lowered in _EMAIL_KEYS:
                cleaned[name] = mask_email(raw_value)
            else:
                cleaned[name] = sanitize(raw_value, key=name)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [sanitize(item, key=key) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


# --------------------------------------------------------------------------- 材料


@dataclass(frozen=True)
class StrategyProfile:
    name: str
    version: str
    strategy_type: str = DEFAULT_STRATEGY_TYPE
    execution: str = DEFAULT_EXECUTION
    max_order_rate_per_second: int = 1
    max_daily_orders: int = 100
    developer: str = DEFAULT_DEVELOPER
    description: str = ""

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("策略名称不能为空")
        if not self.version.strip():
            raise ValueError("策略版本不能为空")
        if self.max_order_rate_per_second <= 0:
            raise ValueError("最高申报速率必须为正")
        if self.max_daily_orders <= 0:
            raise ValueError("单日最高申报笔数必须为正")

    @property
    def high_frequency(self) -> bool:
        return (
            self.max_order_rate_per_second >= HIGH_FREQUENCY_RATE
            or self.max_daily_orders >= HIGH_FREQUENCY_DAILY_ORDERS
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "strategy_type": self.strategy_type,
            "execution": self.execution,
            "max_order_rate_per_second": self.max_order_rate_per_second,
            "max_daily_orders": self.max_daily_orders,
            "developer": self.developer,
            "description": redact_text(self.description),
            "high_frequency": self.high_frequency,
        }


@dataclass(frozen=True)
class ServerInfo:
    host: str
    location: str
    os_name: str
    python_version: str
    broker: str
    gateway: str
    account_masked: str = PLACEHOLDER
    account_type: str = "个人"

    @classmethod
    def from_raw(
        cls,
        *,
        host: str,
        location: str,
        os_name: str,
        python_version: str,
        broker: str,
        gateway: str,
        account_id: str | None = None,
        account_type: str = "个人",
    ) -> ServerInfo:
        return cls(
            host=host.strip(),
            location=location.strip(),
            os_name=os_name.strip(),
            python_version=python_version.strip(),
            broker=broker.strip(),
            gateway=gateway.strip(),
            account_masked=mask_account(account_id),
            account_type=account_type,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": redact_text(self.host),
            "location": redact_text(self.location),
            "os": redact_text(self.os_name),
            "python_version": self.python_version,
            "broker": redact_text(self.broker),
            "gateway": self.gateway,
            "account_masked": self.account_masked,
            "account_type": self.account_type,
        }


@dataclass(frozen=True)
class FundsInfo:
    scale: str = PLACEHOLDER
    source: str = PLACEHOLDER
    leverage: str = PLACEHOLDER

    def to_dict(self) -> dict[str, Any]:
        return {
            "scale": redact_text(self.scale),
            "source": redact_text(self.source),
            "leverage": redact_text(self.leverage),
        }


@dataclass(frozen=True)
class ContactInfo:
    name: str = PLACEHOLDER
    phone: str = PLACEHOLDER
    email: str = PLACEHOLDER

    def masked(self) -> ContactInfo:
        return ContactInfo(
            name=mask_name(self.name),
            phone=mask_phone(self.phone),
            email=mask_email(self.email),
        )

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "phone": self.phone, "email": self.email}


@dataclass(frozen=True)
class RiskParameters:
    max_order_adv_ratio: float = 0.01
    max_stock_asset_ratio: float = 0.05
    max_industry_deviation: float = 0.10
    max_cancel_rate: float = 0.20
    max_daily_drawdown: float = 0.02
    validation_order_cap: float = float(MAX_VALIDATION_ORDER_VALUE)
    cancel_ratio_red_line: float = CANCEL_RATIO_LIMIT
    no_cancel_windows: tuple[str, ...] = ()
    pull_press_threshold: float = 0.04
    pull_press_sse50_threshold: float = 0.02
    wash_trade_threshold: float = 0.10
    kill_switch_drawdown: float = 0.02

    def __post_init__(self) -> None:
        if not self.no_cancel_windows:
            object.__setattr__(
                self,
                "no_cancel_windows",
                tuple(f"{start:%H:%M}–{end:%H:%M}" for start, end in NO_CANCEL_WINDOWS),
            )

    @classmethod
    def from_defaults(
        cls,
        limits: RiskLimits | None = None,
        *,
        validation_order_cap: float = float(MAX_VALIDATION_ORDER_VALUE),
        kill_switch_drawdown: float = 0.02,
    ) -> RiskParameters:
        selected = limits or RiskLimits()
        return cls(
            max_order_adv_ratio=selected.max_order_adv_ratio,
            max_stock_asset_ratio=selected.max_stock_asset_ratio,
            max_industry_deviation=selected.max_industry_deviation,
            max_cancel_rate=selected.max_cancel_rate,
            max_daily_drawdown=selected.max_daily_drawdown,
            validation_order_cap=validation_order_cap,
            cancel_ratio_red_line=CANCEL_RATIO_LIMIT,
            pull_press_threshold=0.04,
            pull_press_sse50_threshold=0.02,
            wash_trade_threshold=0.10,
            kill_switch_drawdown=kill_switch_drawdown,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_order_adv_ratio": self.max_order_adv_ratio,
            "max_stock_asset_ratio": self.max_stock_asset_ratio,
            "max_industry_deviation": self.max_industry_deviation,
            "max_cancel_rate": self.max_cancel_rate,
            "max_daily_drawdown": self.max_daily_drawdown,
            "validation_order_cap": self.validation_order_cap,
            "cancel_ratio_red_line": self.cancel_ratio_red_line,
            "no_cancel_windows": list(self.no_cancel_windows),
            "pull_press_threshold": self.pull_press_threshold,
            "pull_press_sse50_threshold": self.pull_press_sse50_threshold,
            "wash_trade_threshold": self.wash_trade_threshold,
            "kill_switch_drawdown": self.kill_switch_drawdown,
        }


@dataclass(frozen=True)
class FilingMaterial:
    strategy: StrategyProfile
    server: ServerInfo
    funds: FundsInfo
    risk: RiskParameters
    contacts: ContactInfo
    generated_at: datetime
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "disclaimer": DISCLAIMER,
            "strategy": sanitize(self.strategy.to_dict()),
            "server": sanitize(self.server.to_dict()),
            "funds": sanitize(self.funds.to_dict()),
            "risk": sanitize(self.risk.to_dict()),
            "contacts": sanitize(self.contacts.to_dict()),
            "notes": [redact_text(note) for note in self.notes],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    def render_markdown(self) -> str:
        payload = self.to_dict()
        strategy = payload["strategy"]
        server = payload["server"]
        funds = payload["funds"]
        risk = payload["risk"]
        contacts = payload["contacts"]
        lines = [
            "# 程序化交易报备材料（脱敏版）",
            "",
            f"> 生成时间：{_format_dt(self.generated_at)}",
            f"> {DISCLAIMER}",
            "",
            "## 一、策略与软件",
            "",
            _table(
                (
                    ("策略名称", strategy["name"]),
                    ("策略版本", strategy["version"]),
                    ("策略类型", strategy["strategy_type"]),
                    ("执行方式", strategy["execution"]),
                    ("开发主体", strategy["developer"]),
                    ("最高申报速率", f"{strategy['max_order_rate_per_second']} 笔/秒"),
                    ("单日最高申报笔数", f"{strategy['max_daily_orders']} 笔"),
                    ("高频交易档位", "是（需额外报告）" if strategy["high_frequency"] else "否"),
                    ("策略说明", strategy["description"] or "—"),
                )
            ),
            "",
            "## 二、账户与服务器",
            "",
            _table(
                (
                    ("账户（脱敏）", server["account_masked"]),
                    ("账户类型", server["account_type"]),
                    ("开户券商", server["broker"]),
                    ("交易网关", server["gateway"]),
                    ("服务器地址", server["host"]),
                    ("服务器所在地", server["location"]),
                    ("操作系统", server["os"]),
                    ("Python 版本", server["python_version"]),
                )
            ),
            "",
            "## 三、资金信息",
            "",
            _table(
                (
                    ("资金规模", funds["scale"]),
                    ("资金来源", funds["source"]),
                    ("杠杆", funds["leverage"]),
                )
            ),
            "",
            "## 四、风控参数",
            "",
            _table(
                (
                    ("单笔占日均成交量上限", _pct(risk["max_order_adv_ratio"])),
                    ("单票资产占比上限", _pct(risk["max_stock_asset_ratio"])),
                    ("行业偏离上限", _pct(risk["max_industry_deviation"])),
                    ("撤单率上限", _pct(risk["max_cancel_rate"])),
                    ("日回撤上限", _pct(risk["max_daily_drawdown"])),
                    ("验证通道单笔上限", f"{risk['validation_order_cap']:.0f} 元"),
                    ("撤单比例红线", _pct(risk["cancel_ratio_red_line"])),
                    ("不可撤单窗口", "、".join(risk["no_cancel_windows"])),
                    ("3 分钟拉抬阈值（主板）", _pct(risk["pull_press_threshold"])),
                    ("3 分钟拉抬阈值（上证 50）", _pct(risk["pull_press_sse50_threshold"])),
                    ("对倒占比上限", _pct(risk["wash_trade_threshold"])),
                    ("Kill Switch 回撤阈值", _pct(risk["kill_switch_drawdown"])),
                )
            ),
            "",
            "## 五、联络信息（模板）",
            "",
            _table(
                (
                    ("联系人（脱敏）", contacts["name"]),
                    ("联系电话（脱敏）", contacts["phone"]),
                    ("电子邮箱（脱敏）", contacts["email"]),
                )
            ),
            "",
            "## 六、备注",
            "",
        ]
        if payload["notes"]:
            lines.extend(f"- {note}" for note in payload["notes"])
        else:
            lines.append("- 无")
        lines.extend(
            [
                "",
                "## 七、提交说明",
                "",
                "1. 将本材料补全后提交开户券商，由券商核查并在 5 个交易日内报交易所；",
                "2. 策略、服务器、最高申报速率或单日笔数发生重大变更时，"
                "须在下一自然月第 5 个交易日前变更报告；",
                "3. 触及高频档位（≥300 笔/秒或单日 ≥20000 笔）时，"
                "还需额外报告服务器所在地、测试报告与应急方案。",
                "",
            ]
        )
        return "\n".join(lines)


def build_filing_material(
    strategy: StrategyProfile,
    *,
    server: ServerInfo,
    funds: FundsInfo | None = None,
    risk: RiskParameters | None = None,
    contacts: ContactInfo | None = None,
    created_at: datetime | None = None,
    notes: tuple[str, ...] | list[str] = (),
) -> FilingMaterial:
    return FilingMaterial(
        strategy=strategy,
        server=server,
        funds=funds or FundsInfo(),
        risk=risk or RiskParameters.from_defaults(),
        contacts=(contacts or ContactInfo()).masked(),
        generated_at=created_at or datetime.now(UTC),
        notes=tuple(redact_text(note) for note in notes),
    )


def missing_material_fields(material: FilingMaterial) -> tuple[str, ...]:
    """返回缺失的必填字段名；占位符视为已填写。"""
    payload = material.to_dict()
    checks = {
        "策略名称": payload["strategy"]["name"],
        "策略版本": payload["strategy"]["version"],
        "策略类型": payload["strategy"]["strategy_type"],
        "执行方式": payload["strategy"]["execution"],
        "开发主体": payload["strategy"]["developer"],
        "服务器地址": payload["server"]["host"],
        "服务器所在地": payload["server"]["location"],
        "操作系统": payload["server"]["os"],
        "Python 版本": payload["server"]["python_version"],
        "开户券商": payload["server"]["broker"],
        "交易网关": payload["server"]["gateway"],
        "资金规模": payload["funds"]["scale"],
        "资金来源": payload["funds"]["source"],
        "杠杆": payload["funds"]["leverage"],
        "联系人": payload["contacts"]["name"],
        "联系电话": payload["contacts"]["phone"],
        "电子邮箱": payload["contacts"]["email"],
    }
    missing = [label for label, value in checks.items() if not str(value).strip()]
    for label in ("max_order_adv_ratio", "max_stock_asset_ratio", "max_cancel_rate"):
        if float(payload["risk"][label]) <= 0:
            missing.append(label)
    return tuple(missing)


# --------------------------------------------------------------------------- 演练


@dataclass(frozen=True)
class DrillStep:
    name: str
    title: str
    passed: bool
    detail: str
    evidence: dict[str, Any]
    started_at: datetime
    finished_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "passed": self.passed,
            "detail": self.detail,
            "evidence": sanitize(self.evidence),
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
        }


@dataclass(frozen=True)
class TimelineEvent:
    at: datetime
    phase: str
    detail: str
    passed: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "at": self.at.isoformat(),
            "phase": self.phase,
            "detail": self.detail,
            "passed": self.passed,
        }


@dataclass(frozen=True)
class DrillReport:
    strategy_name: str
    strategy_version: str
    dry_run: bool
    started_at: datetime
    finished_at: datetime
    steps: tuple[DrillStep, ...]
    timeline: tuple[TimelineEvent, ...]
    notes: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return all(step.passed for step in self.steps)

    @property
    def failed_steps(self) -> tuple[DrillStep, ...]:
        return tuple(step for step in self.steps if not step.passed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": {"name": self.strategy_name, "version": self.strategy_version},
            "dry_run": self.dry_run,
            "passed": self.passed,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "steps": [step.to_dict() for step in self.steps],
            "timeline": [event.to_dict() for event in self.timeline],
            "notes": [redact_text(note) for note in self.notes],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    def render_markdown(self) -> str:
        passed = sum(1 for step in self.steps if step.passed)
        lines = [
            "# P5 演练报告",
            "",
            f"- 策略：{self.strategy_name} v{self.strategy_version}",
            f"- 模式：{'dry-run（本地仿真，不连接实盘）' if self.dry_run else '实盘连接'}",
            f"- 时间：{_format_dt(self.started_at)} → {_format_dt(self.finished_at)}",
            f"- 总体：{'通过' if self.passed else '失败'}（{passed}/{len(self.steps)}）",
            "",
            "## 时间线",
            "",
            "| 时间 | 阶段 | 详情 | 结果 |",
            "| --- | --- | --- | --- |",
        ]
        for event in self.timeline:
            result = "—" if event.passed is None else ("通过" if event.passed else "失败")
            lines.append(
                f"| {_format_dt(event.at)} | {_cell(event.phase)} | "
                f"{_cell(event.detail)} | {result} |"
            )
        lines.extend(["", "## 演练项", ""])
        for step in self.steps:
            lines.extend(
                [
                    f"### [{'通过' if step.passed else '失败'}] {step.title}",
                    "",
                    f"- 名称：`{step.name}`",
                    f"- 耗时：{_format_dt(step.started_at)} → {_format_dt(step.finished_at)}",
                    f"- 详情：{step.detail}",
                ]
            )
            if step.evidence:
                lines.append(f"- 证据：`{json.dumps(sanitize(step.evidence), ensure_ascii=False)}`")
            lines.append("")
        if self.notes:
            lines.extend(["## 备注", ""])
            lines.extend(f"- {note}" for note in self.notes)
            lines.append("")
        return "\n".join(lines)


class RehearsalGateway:
    """演练用网关：只记录调用，不连接任何外部系统。"""

    name = "rehearsal"

    def __init__(self, status: GatewayStatus = GatewayStatus.CONNECTED) -> None:
        self._status = status
        self.calls: list[tuple[str, str | None]] = []

    @property
    def status(self) -> GatewayStatus:
        return self._status

    def set_status(self, status: GatewayStatus) -> None:
        self._status = status

    def connect(self) -> None:
        self.calls.append(("connect", None))
        self._status = GatewayStatus.CONNECTED

    def submit(self, order: Order) -> Order:
        self.calls.append(("submit", order.order_id))
        return order

    def cancel(self, order_id: str) -> Order:
        self.calls.append(("cancel", order_id))
        return _scenario_order(order_id)

    def query(self, order_id: str) -> Order:
        self.calls.append(("query", order_id))
        return _scenario_order(order_id)

    def heartbeat(self) -> bool:
        self.calls.append(("heartbeat", None))
        return self._status is GatewayStatus.CONNECTED

    def close(self) -> None:
        self.calls.append(("close", None))
        self._status = GatewayStatus.DISCONNECTED


def run_drills(
    strategy: StrategyProfile,
    *,
    dry_run: bool = True,
    clock: Callable[[], datetime] | None = None,
    operator: str = "p5-drill",
) -> DrillReport:
    """执行 Kill Switch、断线、六类红线拒绝演练并生成报告。"""
    now = clock or (lambda: datetime.now(UTC))
    audit = InMemoryAuditLog()
    started_at = now()
    base_date = _as_cn(started_at).date()
    timeline: list[TimelineEvent] = [
        TimelineEvent(started_at, "start", f"{strategy.name} v{strategy.version} 演练开始")
    ]
    steps: list[DrillStep] = []

    def run_step(name: str, title: str, func: Any) -> DrillStep:
        step_started = now()
        try:
            passed, detail, evidence = func()
        except Exception as exc:  # 演练步骤异常必须落为失败项，不能中断整场演练
            passed = False
            detail = f"演练异常：{type(exc).__name__}: {exc}"
            evidence = {"error": f"{type(exc).__name__}: {exc}"}
        step = DrillStep(
            name=name,
            title=title,
            passed=passed,
            detail=detail,
            evidence=dict(evidence),
            started_at=step_started,
            finished_at=now(),
        )
        steps.append(step)
        timeline.append(TimelineEvent(step.finished_at, name, detail, passed))
        return step

    def manual_kill_switch() -> tuple[bool, str, dict[str, Any]]:
        gateway = RehearsalGateway()
        switch = KillSwitch(audit=audit, clock=now)
        guarded = GuardedGateway(gateway, switch)
        order = _scenario_order("p5-kill-1", base_date)
        switch.trip("P5 演练：手动熔断", operator=operator)
        halted = False
        try:
            guarded.submit(order)
        except TradingHalted:
            halted = True
        untouched = not any(call[0] == "submit" for call in gateway.calls)
        passed = halted and untouched and switch.tripped
        detail = (
            "手动熔断后下单被拒，底层网关未收到委托"
            if passed
            else f"手动熔断演练未通过（halted={halted}, untouched={untouched}）"
        )
        return passed, detail, {"halted": halted, "gateway_untouched": untouched}

    def disconnect_pause() -> tuple[bool, str, dict[str, Any]]:
        gateway = RehearsalGateway(status=GatewayStatus.PAUSED)
        switch = KillSwitch(audit=audit, clock=now)
        guarded = GuardedGateway(gateway, switch)
        order = _scenario_order("p5-disconnect-1", base_date)
        guarded.heartbeat()
        halted = False
        try:
            guarded.submit(order)
        except TradingHalted:
            halted = True
        untouched = not any(call[0] == "submit" for call in gateway.calls)
        passed = switch.tripped and halted and untouched and switch.state.source == "auto"
        detail = (
            "网关暂停后自动触发 Kill Switch，下单被拒且未触达底层"
            if passed
            else f"断线演练未通过（tripped={switch.tripped}, halted={halted}）"
        )
        return (
            passed,
            detail,
            {
                "kill_switch_source": switch.state.source,
                "gateway_status": gateway.status.value,
                "halted": halted,
            },
        )

    def red_lines() -> tuple[bool, str, dict[str, Any]]:
        gate = ComplianceGate(audit=audit, clock=now)
        morning = datetime.combine(base_date, time(9, 21), CN_TZ)
        ten_three = datetime.combine(base_date, time(10, 3), CN_TZ)
        ten_thirty = datetime.combine(base_date, time(10, 30), CN_TZ)
        scenarios = (
            (
                "cancel",
                _scenario_order("p5-line-1", base_date, quantity=300_000, price="11.00"),
                ComplianceContext(as_of=morning, limit_up_price=Decimal("11.00")),
            ),
            (
                "submit",
                _scenario_order("p5-line-2", base_date, quantity=100_000, price="10.40"),
                ComplianceContext(
                    as_of=ten_three,
                    price_history=(
                        (datetime.combine(base_date, time(10, 0), CN_TZ), 10.0),
                        (ten_three, 10.4),
                    ),
                ),
            ),
            (
                "submit",
                _scenario_order("p5-line-3", base_date),
                ComplianceContext(as_of=ten_thirty, related_volume=300, total_volume=1000),
            ),
            (
                "cancel",
                _scenario_order("p5-line-4", base_date),
                ComplianceContext(
                    as_of=ten_thirty,
                    canceled_orders=6,
                    submitted_orders=10,
                    order_age_minutes=15,
                    fill_ratio=0.2,
                ),
            ),
        )
        observed: set[str] = set()
        for action, order, context in scenarios:
            try:
                gate.require(order, action, context, operator=operator)
            except ComplianceRejected as exc:
                observed.update(exc.decision.codes)
        expected = {
            CODE_CANCEL_WINDOW,
            CODE_CANCEL_RATIO,
            CODE_LIMIT_UP_CANCEL,
            CODE_UNFILLED_CANCEL,
            CODE_PULL_PRESS,
            CODE_WASH_TRADE,
        }
        passed = observed == expected
        detail = (
            "六类红线全部命中并拒绝"
            if passed
            else f"红线覆盖不完整：缺少 {sorted(expected - observed)}，"
            f"多出 {sorted(observed - expected)}"
        )
        return (
            passed,
            detail,
            {
                "expected": sorted(expected),
                "observed": sorted(observed),
            },
        )

    run_step("kill_switch_manual", "手动 Kill Switch", manual_kill_switch)
    run_step("gateway_disconnect", "网关断线/暂停", disconnect_pause)
    run_step("red_line_reject", "六类红线拒绝", red_lines)

    finished_at = now()
    timeline.append(
        TimelineEvent(
            finished_at,
            "finish",
            "演练通过" if all(step.passed for step in steps) else "演练存在失败项",
            all(step.passed for step in steps),
        )
    )
    notes = [
        "演练使用本地仿真网关，不连接实盘、不发送真实委托。",
        "真实报备提交为人工步骤，系统只生成材料。",
    ]
    if not dry_run:
        notes.append("已尝试连接实盘网关；本报告的演练仍使用本地仿真网关。")
    return DrillReport(
        strategy_name=strategy.name,
        strategy_version=strategy.version,
        dry_run=dry_run,
        started_at=started_at,
        finished_at=finished_at,
        steps=tuple(steps),
        timeline=tuple(timeline),
        notes=tuple(notes),
    )


def export_materials(
    material: FilingMaterial,
    report: DrillReport,
    out_dir: Path | str,
) -> dict[str, Path]:
    """导出四份文件；所有内容经脱敏，不提供明文导出开关。"""
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    paths = {
        "filing_json": directory / "filing_material.json",
        "filing_markdown": directory / "filing_material.md",
        "report_json": directory / "p5_drill_report.json",
        "report_markdown": directory / "p5_drill_report.md",
    }
    paths["filing_json"].write_text(material.to_json() + "\n", encoding="utf-8")
    paths["filing_markdown"].write_text(material.render_markdown(), encoding="utf-8")
    paths["report_json"].write_text(report.to_json() + "\n", encoding="utf-8")
    paths["report_markdown"].write_text(report.render_markdown(), encoding="utf-8")
    return paths


def default_server_info(
    *,
    host: str | None = None,
    location: str = "境内",
    broker: str = PLACEHOLDER,
    gateway: str = "QMT",
    account_id: str | None = None,
) -> ServerInfo:
    return ServerInfo.from_raw(
        host=host or platform.node() or PLACEHOLDER,
        location=location,
        os_name=f"{platform.system()} {platform.release()}".strip(),
        python_version=platform.python_version(),
        broker=broker,
        gateway=gateway,
        account_id=account_id,
    )


def _scenario_order(
    order_id: str,
    order_date: date | None = None,
    *,
    quantity: int = 100,
    price: str = "10.00",
) -> Order:
    return Order(
        order_id=order_id,
        symbol="600000.SH",
        side=OrderSide.BUY,
        quantity=quantity,
        price=Decimal(price),
        order_date=order_date or datetime.now(CN_TZ).date(),
    )


def _as_cn(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=CN_TZ)
    return value.astimezone(CN_TZ)


def _format_dt(value: datetime) -> str:
    return _as_cn(value).strftime("%Y-%m-%d %H:%M:%S")


def _pct(value: float) -> str:
    return f"{float(value):.2%}"


def _cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _table(rows: tuple[tuple[Any, Any], ...]) -> str:
    lines = ["| 字段 | 内容 |", "| --- | --- |"]
    lines.extend(f"| {_cell(label)} | {_cell(value)} |" for label, value in rows)
    return "\n".join(lines)


__all__ = [
    "DEFAULT_DEVELOPER",
    "DEFAULT_EXECUTION",
    "DEFAULT_STRATEGY_TYPE",
    "DISCLAIMER",
    "DrillReport",
    "DrillStep",
    "FilingMaterial",
    "FundsInfo",
    "PLACEHOLDER",
    "REDACTED",
    "RehearsalGateway",
    "RiskParameters",
    "ServerInfo",
    "StrategyProfile",
    "TimelineEvent",
    "build_filing_material",
    "default_server_info",
    "export_materials",
    "mask_account",
    "mask_email",
    "mask_name",
    "mask_phone",
    "missing_material_fields",
    "redact_text",
    "run_drills",
    "sanitize",
]
