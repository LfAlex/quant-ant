"""结构化数据 → 1–3 句中文解释（票 41）。

- 默认关闭；`QUANT_LLM_ENABLED=1` 且存在 `DEEPSEEK_API_KEY` 时才调用外部 API
- 关闭 / 无 key / 超时 / 限流 / 空响应一律降级为模板文案，不阻塞页面
- 成功结果按输入哈希缓存到磁盘，避免重复计费
- 提示词只允许转述输入中的数值与标签，禁止因果推断和投资建议
- 所有输出都带「AI 生成，仅供参考」标记；本模块不被信号与撮合路径引用
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from quant.core.logger import logger
from quant.llm.client import ChatClient

DISCLAIMER = "AI 生成，仅供参考"
EXPLAIN_KINDS = ("selection", "backtest", "market")
_MAX_CHARS = 600
_SYSTEM_PROMPT = (
    "你是 A 股量化研究报告的文字转述器。只允许复述输入 JSON 中出现的数值、名称与标签；"
    "禁止补充外部信息，禁止推断因果关系，禁止预测未来涨跌，禁止给出买卖建议。"
    "用 1-3 句简体中文回答，不使用 Markdown，不重复免责声明。"
)


@dataclass(frozen=True)
class Explanation:
    """一次解释结果；source=template 表示模板降级。"""

    kind: str
    text: str
    source: Literal["llm", "template"]
    cached: bool = False
    reason: str | None = None
    disclaimer: str = DISCLAIMER

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "text": self.text,
            "source": self.source,
            "cached": self.cached,
            "reason": self.reason,
            "disclaimer": self.disclaimer,
        }


class Explainer:
    """解释器；`client` 可注入用于测试或替换模型供应商。"""

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
        cache_dir: Path | str | None = None,
        client: Callable[[str], str] | None = None,
    ) -> None:
        self.enabled = _env_flag("QUANT_LLM_ENABLED") if enabled is None else enabled
        self.api_key = (
            api_key or os.getenv("DEEPSEEK_API_KEY") or os.getenv("QUANT_DEEPSEEK_API_KEY")
        )
        self.base_url = (
            base_url or os.getenv("QUANT_DEEPSEEK_BASE_URL") or "https://api.deepseek.com"
        ).rstrip("/")
        self.model = model or os.getenv("QUANT_DEEPSEEK_MODEL") or "deepseek-chat"
        self.timeout = (
            timeout if timeout is not None else float(os.getenv("QUANT_LLM_TIMEOUT", "10"))
        )
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._client = client

    def explain(self, kind: str, payload: Mapping[str, Any]) -> Explanation:
        """生成解释；失败时返回模板，异常不向上抛出。"""
        if kind not in EXPLAIN_KINDS:
            raise ValueError(f"未知解释类型 {kind!r}，可选：{list(EXPLAIN_KINDS)}")
        data = _jsonable(payload)
        template = _template(kind, data)
        if not self.enabled:
            return Explanation(kind, template, "template", reason="disabled")
        if not self.api_key:
            return Explanation(kind, template, "template", reason="no_api_key")

        key = _cache_key(kind, data, self.model)
        cached = self._read_cache(key)
        if cached is not None:
            return Explanation(kind, cached, "llm", cached=True)

        prompt = _build_prompt(kind, data)
        try:
            text = self._call(prompt)
        except Exception as exc:  # noqa: BLE001 - 外部失败必须降级
            logger.warning("LLM 解释失败，降级模板：{}: {}", type(exc).__name__, exc)
            return Explanation(kind, template, "template", reason=f"llm_error:{type(exc).__name__}")
        text = _clean(text)
        if not text:
            logger.warning("LLM 返回空文案，降级模板")
            return Explanation(kind, template, "template", reason="empty_response")

        self._write_cache(key, text)
        return Explanation(kind, text, "llm")

    # ---- 外部调用 ----

    def _call(self, prompt: str) -> str:
        if self._client is not None:
            return self._client(prompt)
        return self._post_deepseek(prompt)

    def _post_deepseek(self, prompt: str) -> str:
        result = ChatClient(
            api_key=self.api_key or "",
            base_url=self.base_url,
            model=self.model,
            timeout=self.timeout,
        ).chat(_SYSTEM_PROMPT, prompt, temperature=0.2, max_tokens=220)
        return result.text

    # ---- 缓存 ----

    def _cache_path(self, key: str) -> Path | None:
        if self.cache_dir is None:
            return None
        return self.cache_dir / f"{key}.json"

    def _read_cache(self, key: str) -> str | None:
        path = self._cache_path(key)
        if path is None or not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            text = str(data.get("text") or "")
            return text or None
        except (OSError, ValueError):
            logger.warning("LLM 缓存损坏：{}", path)
            return None

    def _write_cache(self, key: str, text: str) -> None:
        path = self._cache_path(key)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(".tmp")
            temp.write_text(
                json.dumps(
                    {
                        "text": text,
                        "model": self.model,
                        "created_at": int(time.time()),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            temp.replace(path)
        except OSError as exc:
            logger.warning("LLM 缓存写入失败：{}", exc)


# ---- 模板与提示词 ----


def _template(kind: str, payload: Mapping[str, Any]) -> str:
    if kind == "selection":
        return _selection_template(payload)
    if kind == "backtest":
        return _backtest_template(payload)
    return _market_template(payload)


def _selection_template(payload: Mapping[str, Any]) -> str:
    day = payload.get("trade_date") or payload.get("date") or "当日"
    strategy = payload.get("strategy_name") or payload.get("strategy") or "策略"
    symbol = payload.get("symbol") or "标的"
    rank = payload.get("rank")
    score = payload.get("score")
    parts = [f"{day} 策略「{strategy}」"]
    if rank is not None:
        parts.append(f"第 {_fmt(rank)} 名 {symbol}")
    else:
        parts.append(f"标的 {symbol}")
    if score is not None:
        parts.append(f"综合得分 {_fmt(score)}")
    weight = payload.get("weight")
    if weight is not None:
        parts.append(f"权重 {_fmt_pct(weight)}")
    contributions = payload.get("factor_contributions") or {}
    if isinstance(contributions, Mapping) and contributions:
        ranked: list[tuple[str, float]] = []
        for name, value in contributions.items():
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            ranked.append((str(name), number))
        ranked.sort(key=lambda item: abs(item[1]), reverse=True)
        detail = "、".join(f"{name} {_fmt(value, signed=True)}" for name, value in ranked[:2])
        if detail:
            parts.append(f"主要贡献因子：{detail}")
    reasons = payload.get("reason_codes") or []
    if isinstance(reasons, Sequence) and not isinstance(reasons, str) and reasons:
        parts.append(f"标签：{'、'.join(str(item) for item in reasons[:3])}")
    return "；".join(parts) + "。"


def _backtest_template(payload: Mapping[str, Any]) -> str:
    metrics = payload.get("metrics") if isinstance(payload.get("metrics"), Mapping) else payload
    period = payload.get("period") if isinstance(payload.get("period"), Mapping) else {}
    start = period.get("start") or payload.get("start") or "区间起点"
    end = period.get("end") or payload.get("end") or "区间终点"
    sentences = [
        f"回测区间 {start} 至 {end}，"
        f"总收益 {_fmt_pct(metrics.get('total_return'))}，"
        f"年化 {_fmt_pct(metrics.get('annualized_return'))}。",
        f"最大回撤 {_fmt_pct(metrics.get('max_drawdown'))}，"
        f"夏普 {_fmt(metrics.get('sharpe_ratio'))}，"
        f"换手 {_fmt(metrics.get('turnover'))}。",
    ]
    trades = metrics.get("n_trades") or payload.get("n_trades")
    fills = metrics.get("fills") or payload.get("fills")
    cost = metrics.get("total_cost") or payload.get("total_cost")
    details: list[str] = []
    if trades is not None:
        details.append(f"成交 {_fmt(trades)} 笔")
    if fills is not None and fills != trades:
        details.append(f"成交笔数 {_fmt(fills)}")
    if cost is not None:
        details.append(f"成本 {_fmt(cost)} 元")
    if details:
        sentences.append("，".join(details) + "。")
    return "".join(sentences)


def _market_template(payload: Mapping[str, Any]) -> str:
    breadth = payload.get("breadth") if isinstance(payload.get("breadth"), Mapping) else {}
    limit_stats = (
        payload.get("limit_stats") if isinstance(payload.get("limit_stats"), Mapping) else {}
    )
    sentiment = payload.get("sentiment") if isinstance(payload.get("sentiment"), Mapping) else {}
    day = payload.get("trade_date") or payload.get("date") or "当日"
    return (
        f"{day} 上涨 {_fmt(breadth.get('up'))} 家、下跌 {_fmt(breadth.get('down'))} 家，"
        f"上涨占比 {_fmt_pct(breadth.get('up_ratio'))}。"
        f"涨停 {_fmt(limit_stats.get('limit_up'))} 家，"
        f"炸板 {_fmt(limit_stats.get('limit_break'))} 家，"
        f"最高 {_fmt(limit_stats.get('max_boards'))} 板。"
        f"情绪温度 {_fmt(sentiment.get('thermometer'))}，"
        f"阶段「{sentiment.get('stage') or '未知'}」，"
        f"趋势「{sentiment.get('trend') or '未知'}」。"
    )


def _build_prompt(kind: str, payload: Mapping[str, Any]) -> str:
    kind_label = {"selection": "选股信号", "backtest": "回测摘要", "market": "市场复盘"}[kind]
    return (
        f"请把下面的{kind_label} JSON 转述为 1-3 句中文。"
        "只能使用 JSON 中的数值、名称和标签，不得补充或推断。"
        "禁止推断因果关系，禁止预测未来涨跌，禁止给出买卖建议。\n"
        + json.dumps(payload, ensure_ascii=False, sort_keys=True)
    )


# ---- 工具 ----


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _cache_key(kind: str, payload: Any, model: str) -> str:
    raw = json.dumps(
        {"kind": kind, "payload": payload, "model": model},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _clean(text: str) -> str:
    cleaned = text.strip().strip("`").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
    return cleaned[:_MAX_CHARS]


def _fmt(value: Any, *, signed: bool = False) -> str:
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number.is_integer():
        return f"{int(number):+d}" if signed else str(int(number))
    return f"{number:+.2f}" if signed else f"{number:.2f}"


def _fmt_pct(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.2%}"
    except (TypeError, ValueError):
        return str(value)


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")
