"""交易网关（票 42）：协议 + 本地仿真。

- `TradeGateway` 抽象 connect/submit/cancel/query/heartbeat，真实券商实现可替换
- `PaperGateway` 复用回测撮合器：滑点、部分成交、涨跌停/停牌语义
- 订单、账户与持仓写入本地 JSON 快照，重启后可恢复
- 随机拒单/断线注入按 `seed` 可复现；断线或心跳超时 30 秒进入暂停态
- 默认 dry-run：只做本地仿真，不连接任何真实券商
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import pandas as pd

from quant.account import Account, Position
from quant.fees import FeeCalculator
from quant.matcher import (
    BarData,
    DealTiming,
    MarketRule,
    Matcher,
    Order,
    OrderSide,
    OrderStatus,
)

HEARTBEAT_TIMEOUT_SECONDS = 30.0
DEFAULT_STATE_ROOT = Path("data/paper")
_DEFAULT_STATE = object()
_GROWTH_PREFIXES = ("300", "301", "688", "689")


class GatewayError(Exception):
    """网关错误基类。"""


class NotConnectedError(GatewayError):
    """未连接时调用交易接口。"""


class GatewayPausedError(NotConnectedError):
    """断线或心跳超时后的暂停态。"""


class DuplicateOrderError(GatewayError):
    """订单号重复提交。"""


class OrderNotFoundError(GatewayError):
    """订单号不存在。"""


class CancelRejectedError(GatewayError):
    """订单已终结，无法撤销。"""


class InvalidOrderError(GatewayError):
    """订单参数非法。"""


class GatewayStatus(Enum):
    DISCONNECTED = "disconnected"
    CONNECTED = "connected"
    PAUSED = "paused"


@runtime_checkable
class TradeGateway(Protocol):
    """交易网关协议；真实券商适配器需实现同一组方法。"""

    def connect(self) -> None: ...

    def submit(self, order: Order) -> Order: ...

    def cancel(self, order_id: str) -> Order: ...

    def query(self, order_id: str) -> Order: ...

    def heartbeat(self) -> bool: ...


class _SlippageMatcher(Matcher):
    """在撮合价上叠加固定滑点，并按板块识别涨跌停比例。"""

    def __init__(
        self,
        *,
        deal_timing: DealTiming,
        participation_rate_cap: Decimal,
        slippage: Decimal,
        rules: Mapping[str, MarketRule],
    ) -> None:
        super().__init__(deal_timing=deal_timing, participation_rate_cap=participation_rate_cap)
        self.slippage = slippage
        self._rules = dict(rules)

    def get_market_rule(self, symbol: str, trade_date: date | None = None) -> MarketRule:
        code, _, suffix = symbol.partition(".")
        if code.startswith(_GROWTH_PREFIXES):
            return self._rules["SH_GROWTH" if suffix == "SH" else "SZ_GROWTH"]
        return self._rules.get(suffix, self._rules["SH"])

    def calculate_fill_price(
        self,
        order: Order,
        bar: BarData,
        fill_base: Decimal | None = None,
    ) -> Decimal:
        base = super().calculate_fill_price(order, bar, fill_base)
        multiplier = (
            Decimal("1") + self.slippage
            if order.side == OrderSide.BUY
            else Decimal("1") - self.slippage
        )
        return (base * multiplier).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass
class PaperGateway:
    """本地仿真网关。"""

    account_id: str = "paper"
    initial_cash: Decimal = Decimal("1000000")
    initial_account: Account | None = None
    deal_timing: DealTiming = DealTiming.CURRENT_BAR
    participation_rate_cap: Decimal = Decimal("0.1")
    slippage: Decimal = Decimal("0.001")
    reject_probability: float = 0.0
    disconnect_probability: float = 0.0
    seed: int | None = None
    heartbeat_timeout_seconds: float = HEARTBEAT_TIMEOUT_SECONDS
    state_path: Path | str | None = _DEFAULT_STATE  # type: ignore[assignment]
    dry_run: bool = True
    clock: Callable[[], datetime] | None = None
    bars: pd.DataFrame | Iterable[BarData] | None = None
    market_rules: Mapping[str, MarketRule] | None = None
    _status: GatewayStatus = field(default=GatewayStatus.DISCONNECTED, init=False)
    _last_heartbeat: datetime | None = field(default=None, init=False)
    _orders: dict[str, Order] = field(default_factory=dict, init=False)
    _open: dict[str, Order] = field(default_factory=dict, init=False)
    _bars: dict[tuple[date, str], BarData] = field(default_factory=dict, init=False)
    _last_prices: dict[str, Decimal] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        if not 0 <= self.reject_probability <= 1:
            raise ValueError("reject_probability 必须在 [0, 1] 内")
        if not 0 <= self.disconnect_probability <= 1:
            raise ValueError("disconnect_probability 必须在 [0, 1] 内")
        if self.participation_rate_cap <= 0:
            raise ValueError("participation_rate_cap 必须为正")
        if self.heartbeat_timeout_seconds <= 0:
            raise ValueError("heartbeat_timeout_seconds 必须为正")
        self._rng = random.Random(self.seed)
        self._clock = self.clock or datetime.now
        self._rules = dict(self.market_rules or default_market_rules())
        self._account = self.initial_account or Account(
            account_id=self.account_id, cash=self.initial_cash
        )
        self._matcher = _SlippageMatcher(
            deal_timing=self.deal_timing,
            participation_rate_cap=self.participation_rate_cap,
            slippage=self.slippage,
            rules=self._rules,
        )
        self._fees = FeeCalculator()
        for rule in self._rules.values():
            self._fees.register_market_rule(rule)
        self._path = self._resolve_path(self.state_path)
        if self.bars is not None:
            self.add_bars(self.bars)

    # ---- 生命周期 ----

    @property
    def status(self) -> GatewayStatus:
        return self._status

    @property
    def account(self) -> Account:
        return self._account

    @property
    def open_orders(self) -> list[Order]:
        return list(self._open.values())

    def connect(self) -> None:
        """建立仿真连接；存在状态快照时先恢复。"""
        if self._path is not None and self._path.exists():
            self._load()
        self._status = GatewayStatus.CONNECTED
        self._last_heartbeat = self._clock()

    def disconnect(self) -> None:
        """模拟链路中断。"""
        self._status = GatewayStatus.PAUSED
        self._persist()

    def heartbeat(self, ok: bool = True) -> bool:
        """心跳；失败或暂停后需显式 connect/成功心跳恢复。"""
        if not ok:
            self._status = GatewayStatus.PAUSED
            return False
        if self._status == GatewayStatus.DISCONNECTED:
            raise NotConnectedError("网关未连接")
        self.check_health()
        if self._status == GatewayStatus.PAUSED:
            self._status = GatewayStatus.CONNECTED
        self._last_heartbeat = self._clock()
        return True

    def check_health(self, now: datetime | None = None) -> GatewayStatus:
        """心跳超时自动进入暂停态。"""
        if self._status != GatewayStatus.CONNECTED:
            return self._status
        moment = now or self._clock()
        last = self._last_heartbeat or moment
        if (moment - last).total_seconds() > self.heartbeat_timeout_seconds:
            self._status = GatewayStatus.PAUSED
        return self._status

    # ---- 交易接口 ----

    def submit(self, order: Order) -> Order:
        """提交订单；重复 ID、暂停态和非法参数均抛出明确异常。"""
        self._ensure_connected()
        if order.order_id in self._orders:
            raise DuplicateOrderError(f"订单号重复：{order.order_id}")
        self._validate_order(order)

        if self._should(self.disconnect_probability):
            self._status = GatewayStatus.PAUSED
            raise GatewayPausedError("模拟断线：订单未受理")
        if self._should(self.reject_probability):
            order.status = OrderStatus.REJECTED
            order.reject_reason = "injected_reject"
            self._orders[order.order_id] = order
            self._persist()
            return order

        self._orders[order.order_id] = order
        self._open[order.order_id] = order
        if self._try_match(order) and order.status in (
            OrderStatus.FILLED,
            OrderStatus.REJECTED,
        ):
            self._close(order)
        self._persist()
        return order

    def cancel(self, order_id: str) -> Order:
        """撤销未终结订单；已成交/已拒绝/已撤销订单拒绝撤销。"""
        self._ensure_connected()
        order = self._orders.get(order_id)
        if order is None:
            raise OrderNotFoundError(f"订单不存在：{order_id}")
        if order.status not in (
            OrderStatus.PENDING,
            OrderStatus.PARTIAL,
            OrderStatus.DEFERRED,
        ):
            raise CancelRejectedError(f"订单 {order_id} 状态 {order.status.value} 不可撤销")
        order.status = OrderStatus.CANCELLED
        self._close(order)
        self._persist()
        return order

    def query(self, order_id: str) -> Order:
        """查询订单；不存在时抛 OrderNotFoundError。"""
        self._ensure_connected()
        order = self._orders.get(order_id)
        if order is None:
            raise OrderNotFoundError(f"订单不存在：{order_id}")
        return order

    def query_positions(self) -> dict[str, Position]:
        return dict(self._account.positions)

    def account_snapshot(self) -> dict[str, Any]:
        return {
            "account_id": self._account.account_id,
            "cash": str(self._account.cash),
            "positions": {
                symbol: {
                    "quantity": position.quantity,
                    "available_quantity": position.available_quantity,
                    "avg_cost": str(position.avg_cost),
                    "buy_date": position.buy_date.isoformat() if position.buy_date else None,
                }
                for symbol, position in self._account.positions.items()
            },
            "trade_count": len(self._account.trade_history),
            "open_orders": len(self._open),
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "status": self._status.value,
            "dry_run": self.dry_run,
            "last_heartbeat": self._last_heartbeat.isoformat() if self._last_heartbeat else None,
            **self.account_snapshot(),
        }

    # ---- 行情与撮合 ----

    def add_bars(self, bars: pd.DataFrame | Iterable[BarData]) -> None:
        """加载或更新 bar；DataFrame 支持 date/trade_date 两种日期列名。"""
        if isinstance(bars, pd.DataFrame):
            self._load_frame(bars)
            return
        for bar in bars:
            self._bars[(bar.trade_date, bar.symbol)] = bar

    def on_bar(self, bar: BarData) -> None:
        """新 bar 到达：撮合该标的所有未完成订单。"""
        self._ensure_connected()
        self._bars[(bar.trade_date, bar.symbol)] = bar
        for order in list(self._open.values()):
            if order.symbol != bar.symbol or order.order_date > bar.trade_date:
                continue
            self._match_order(order, bar)
        self._persist()

    def _load_frame(self, frame: pd.DataFrame) -> None:
        if frame.empty:
            return
        df = frame.copy()
        if "trade_date" not in df.columns:
            if "date" not in df.columns:
                raise ValueError("bar 缺少 trade_date/date 列")
            df = df.rename(columns={"date": "trade_date"})
        missing = {"trade_date", "symbol", "open", "close"} - set(df.columns)
        if missing:
            raise ValueError(f"bar 缺少列 {sorted(missing)}")
        df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.date
        df["symbol"] = df["symbol"].astype(str)
        if "pre_close" not in df.columns:
            df["pre_close"] = df.groupby("symbol", sort=False)["close"].shift(1)
        df["pre_close"] = df["pre_close"].fillna(df["close"])
        for column in ("open", "high", "low", "close", "pre_close", "volume"):
            if column not in df.columns:
                df[column] = df["close"] if column != "volume" else 0
            df[column] = pd.to_numeric(df[column], errors="coerce")
        columns = [
            "trade_date",
            "symbol",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "pre_close",
            "is_suspended",
            "is_delisting",
        ]
        rows = df.reindex(columns=columns, fill_value=False).itertuples(index=False, name=None)
        for day, symbol, opening, high, low, close, volume, pre_close, suspended, delisting in rows:
            bar = BarData(
                trade_date=day,
                symbol=symbol,
                open=_dec(opening),
                high=_dec(high),
                low=_dec(low),
                close=_dec(close),
                volume=int(volume or 0),
                pre_close=_dec(pre_close),
                is_suspended=bool(suspended),
                is_delisting=bool(delisting),
            )
            self._bars[(bar.trade_date, bar.symbol)] = bar

    def _bar_for(self, symbol: str, order_date: date) -> BarData | None:
        exact = self._bars.get((order_date, symbol))
        if exact is not None:
            return exact
        candidates = sorted(
            (day, bar)
            for (day, name), bar in self._bars.items()
            if name == symbol and day >= order_date
        )
        return candidates[0][1] if candidates else None

    def _try_match(self, order: Order) -> bool:
        bar = self._bar_for(order.symbol, order.order_date)
        if bar is None:
            return False
        self._match_order(order, bar)
        return True

    def _match_order(self, order: Order, bar: BarData) -> None:
        before = order.filled_quantity
        matched = self._matcher.match(order, bar)
        if matched.status == OrderStatus.REJECTED:
            matched.reject_reason = matched.reject_reason or "matcher_rejected"
            self._close(matched)
            return
        delta = matched.filled_quantity - before
        if delta <= 0:
            return

        self._account.update_date(bar.trade_date)
        fee = self._fees.calculate_fee_for_order(matched, matched.filled_price or bar.close, delta)
        synthetic = Order(
            order_id=matched.order_id,
            symbol=matched.symbol,
            side=matched.side,
            quantity=delta,
            filled_quantity=delta,
            filled_price=matched.filled_price,
            deal_date=matched.deal_date,
            status=OrderStatus.FILLED,
        )
        try:
            self._account.process_order(synthetic, fee.total)
        except ValueError as exc:
            matched.status = OrderStatus.REJECTED
            matched.reject_reason = f"account_rejected:{exc}"
            self._close(matched)
            return
        if synthetic.status == OrderStatus.REJECTED:
            matched.status = OrderStatus.REJECTED
            matched.reject_reason = "account_rejected"
            self._close(matched)
            return

        self._last_prices[bar.symbol] = bar.close
        if matched.status == OrderStatus.FILLED:
            self._close(matched)

    # ---- 内部 ----

    def _ensure_connected(self) -> None:
        state = self.check_health()
        if state == GatewayStatus.CONNECTED:
            return
        if state == GatewayStatus.PAUSED:
            raise GatewayPausedError("网关处于暂停态，请先恢复连接")
        raise NotConnectedError("网关未连接")

    def _validate_order(self, order: Order) -> None:
        if not order.order_id:
            raise InvalidOrderError("订单号不能为空")
        if order.quantity <= 0:
            raise InvalidOrderError(f"订单数量必须为正，当前 {order.quantity}")
        if not order.symbol:
            raise InvalidOrderError("标的代码不能为空")
        if not isinstance(order.side, OrderSide):
            raise InvalidOrderError(f"未知方向 {order.side!r}")
        if order.order_date is None:
            raise InvalidOrderError("订单缺少下单日期")

    def _should(self, probability: float) -> bool:
        return probability > 0 and self._rng.random() < probability

    def _close(self, order: Order) -> None:
        self._open.pop(order.order_id, None)

    def _resolve_path(self, state_path: Path | str | None) -> Path | None:
        if state_path is None:
            return None
        if state_path is _DEFAULT_STATE:
            safe = self.account_id.replace("/", "_").replace("..", "_")
            return DEFAULT_STATE_ROOT / f"{safe}.json"
        return Path(state_path)

    # ---- 持久化 ----

    def _persist(self) -> None:
        if self._path is None:
            return
        payload = {
            "version": 1,
            "account": {
                "account_id": self._account.account_id,
                "cash": str(self._account.cash),
                "current_date": self._account.current_date.isoformat()
                if self._account.current_date
                else None,
                "positions": [
                    {
                        "symbol": position.symbol,
                        "quantity": position.quantity,
                        "available_quantity": position.available_quantity,
                        "avg_cost": str(position.avg_cost),
                        "buy_date": position.buy_date.isoformat() if position.buy_date else None,
                    }
                    for position in self._account.positions.values()
                ],
                "trade_history": _jsonable(self._account.trade_history),
            },
            "orders": [_order_to_dict(order) for order in self._orders.values()],
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._path.with_suffix(".tmp")
            temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(self._path)
        except OSError:
            # 本地快照失败不应阻断仿真交易
            pass

    def _load(self) -> None:
        assert self._path is not None
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        account = payload.get("account") or {}
        positions = {
            item["symbol"]: Position(
                symbol=str(item["symbol"]),
                quantity=int(item.get("quantity") or 0),
                available_quantity=int(item.get("available_quantity") or 0),
                avg_cost=Decimal(str(item.get("avg_cost") or "0")),
                buy_date=_parse_date(item.get("buy_date")),
            )
            for item in account.get("positions") or []
        }
        current_date = _parse_date(account.get("current_date"))
        self._account = Account(
            account_id=str(account.get("account_id") or self.account_id),
            cash=Decimal(str(account.get("cash") or self.initial_cash)),
            positions=positions,
            trade_history=list(account.get("trade_history") or []),
            current_date=current_date,  # type: ignore[arg-type]
        )
        self._orders = {}
        self._open = {}
        for item in payload.get("orders") or []:
            order = _order_from_dict(item)
            self._orders[order.order_id] = order
            if order.status in (
                OrderStatus.PENDING,
                OrderStatus.PARTIAL,
                OrderStatus.DEFERRED,
            ):
                self._open[order.order_id] = order


def default_market_rules() -> dict[str, MarketRule]:
    """SH/SZ/创业板/科创板/北交所默认费率与涨跌停。"""

    def rule(market: str, limit: str, transfer: str) -> MarketRule:
        return MarketRule(
            market=market,
            limit_ratio=Decimal(limit),
            commission_rate=Decimal("0.0003"),
            min_commission=Decimal("5"),
            stamp_tax_rate=Decimal("0.0005"),
            transfer_fee_rate=Decimal(transfer),
            first_day_no_limit=True,
        )

    return {
        "SH": rule("SH", "0.10", "0.00002"),
        "SZ": rule("SZ", "0.10", "0"),
        "SH_GROWTH": rule("SH", "0.20", "0.00002"),
        "SZ_GROWTH": rule("SZ", "0.20", "0"),
        "BJ": rule("BJ", "0.30", "0"),
    }


def _dec(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _parse_date(value: Any) -> date | None:
    return date.fromisoformat(str(value)) if value else None


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _order_to_dict(order: Order) -> dict[str, Any]:
    return {
        "order_id": order.order_id,
        "symbol": order.symbol,
        "side": order.side.value,
        "quantity": order.quantity,
        "price": str(order.price) if order.price is not None else None,
        "order_date": order.order_date.isoformat() if order.order_date else None,
        "status": order.status.value,
        "filled_quantity": order.filled_quantity,
        "filled_price": str(order.filled_price) if order.filled_price is not None else None,
        "deal_date": order.deal_date.isoformat() if order.deal_date else None,
        "defer_count": order.defer_count,
        "reject_reason": order.reject_reason,
    }


def _order_from_dict(item: Mapping[str, Any]) -> Order:
    return Order(
        order_id=str(item["order_id"]),
        symbol=str(item["symbol"]),
        side=OrderSide(item["side"]),
        quantity=int(item["quantity"]),
        price=Decimal(str(item["price"])) if item.get("price") is not None else None,
        order_date=_parse_date(item.get("order_date")),  # type: ignore[arg-type]
        status=OrderStatus(item["status"]),
        filled_quantity=int(item.get("filled_quantity") or 0),
        filled_price=(
            Decimal(str(item["filled_price"])) if item.get("filled_price") is not None else None
        ),
        deal_date=_parse_date(item.get("deal_date")),
        defer_count=int(item.get("defer_count") or 0),
        reject_reason=item.get("reject_reason"),
    )
