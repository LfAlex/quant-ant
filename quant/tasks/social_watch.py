"""任务中心「博主发言监听」执行器（kind=social_watch）。

对监听名单逐个拉主页时间线：首次检查只建基线，之后只把库里没有的帖子当新发言，
按博主聚合为一条 alert 通知（走 `NotifyRouter` 的 dedupe 留痕）。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date
from typing import Any

from psycopg.connection import Connection

from quant.core.config import get_settings
from quant.data.social import PROVIDER_NAMES, build_providers
from quant.data.social.runner import run_social_watch
from quant.data.social.store import load_watches
from quant.notify import build_router
from quant.tasks.service import TaskService

_MAX_AUTHOR_IDS = 500


def _platforms(value: Any) -> list[str]:
    if value is None:
        return list(PROVIDER_NAMES)
    if isinstance(value, str):
        items = [part.strip().lower() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [str(part).strip().lower() for part in value]
    else:
        raise ValueError("platforms 必须是字符串或字符串数组")
    platforms = [item for item in dict.fromkeys(items) if item]
    if not platforms:
        raise ValueError("platforms 不能为空")
    unknown = [item for item in platforms if item not in PROVIDER_NAMES]
    if unknown:
        raise ValueError(f"未知社区平台：{unknown}（可选 {sorted(PROVIDER_NAMES)}）")
    return platforms


def _author_ids(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [str(part).strip() for part in value]
    else:
        raise ValueError("author_ids 必须是字符串或字符串数组")
    ids = [item for item in dict.fromkeys(items) if item]
    if len(ids) > _MAX_AUTHOR_IDS:
        raise ValueError(f"author_ids 一次最多 {_MAX_AUTHOR_IDS} 个")
    return ids


def normalize_social_watch_params(params: Mapping[str, Any]) -> dict[str, Any]:
    raw_date = params.get("trade_date") or params.get("biz_date")
    try:
        trade_date = date.fromisoformat(str(raw_date)) if raw_date else date.today()
    except ValueError as exc:
        raise ValueError("trade_date 必须是 YYYY-MM-DD") from exc

    def _bounded_int(key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(params.get(key, default))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} 必须是整数") from exc
        if not low <= value <= high:
            raise ValueError(f"{key} 必须在 {low}~{high} 之间")
        return value

    return {
        "trade_date": trade_date.isoformat(),
        "platforms": _platforms(params.get("platforms")),
        "author_ids": _author_ids(params.get("author_ids")),
        "pages": _bounded_int("pages", 1, 1, 5),
        "lookback_days": _bounded_int("lookback_days", 3, 1, 30),
        "notify": bool(params.get("notify", True)),
        "dry_run": bool(params.get("dry_run", False)),
    }


def execute_social_watch(
    *,
    task_service: TaskService,
    task_id: int,
    connect_fn: Callable[[], Connection],
    params: Mapping[str, Any],
    notify_factory: Callable[..., Any] | None = None,
) -> None:
    try:
        normalized = normalize_social_watch_params(params)
        settings = get_settings()
        providers = build_providers(settings, names=normalized["platforms"])
        if not providers:
            raise ValueError(f"平台 {normalized['platforms']} 全部不可用（或未配置）")

        conn = connect_fn()
        try:
            targets = load_watches(conn, platforms=normalized["platforms"])
            if normalized["author_ids"]:
                wanted = set(normalized["author_ids"])
                targets = [
                    row
                    for row in targets
                    if row["author_id"] in wanted
                    or f"{row['platform']}:{row['author_id']}" in wanted
                ]
            if not targets:
                task_service.succeed(
                    task_id,
                    {**normalized, "report": {"authors": 0}, "hint": "监听名单为空"},
                )
                return
            router = None
            send = None
            if normalized["notify"]:
                factory = notify_factory or build_router
                router = factory(settings, conn=conn)
                send = router.send
            task_service.progress(
                task_id,
                0,
                total=len(targets),
                message=f"开始检查 {len(targets)} 位博主",
            )

            def _on_progress(done: int, total: int) -> None:
                task_service.progress(task_id, done, total=total, message=f"已检查 {done}/{total}")

            report = run_social_watch(
                conn,
                providers,
                biz_date=date.fromisoformat(normalized["trade_date"]),
                authors=targets,
                pages=normalized["pages"],
                lookback_days=normalized["lookback_days"],
                dry_run=normalized["dry_run"],
                notify=send,
                progress=_on_progress,
            )
            if not normalized["dry_run"]:
                conn.commit()
        finally:
            conn.close()

        detail = report.to_dict()
        payload = {**normalized, "report": detail}
        summary = (
            f"监听 {report.authors} 位博主：ok {report.ok} / empty {report.empty} "
            f"/ failed {report.failed} / blocked {report.blocked}；"
            f"首检基线 {report.baseline}，新发言 {report.new_items} 条（入库 {report.inserted}），"
            f"提醒 {report.notified} 条"
        )
        evaluated = report.ok + report.empty + report.failed
        failed_ratio = report.failed / evaluated if evaluated else 0.0
        task_service.progress(
            task_id, report.authors, total=max(1, report.authors), message=summary
        )
        if failed_ratio > 0.5:
            task_service.fail(task_id, f"{summary}；失败占比 {failed_ratio:.0%}", payload)
        else:
            task_service.succeed(task_id, payload)
    except Exception as exc:  # noqa: BLE001 - 后台任务异常写入统一终态
        task_service.fail(task_id, f"{type(exc).__name__}: {exc}", {})


__all__ = ["execute_social_watch", "normalize_social_watch_params"]
