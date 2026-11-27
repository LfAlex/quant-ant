"""因子注册 bootstrap：扫描因子包并显式注册。

装饰器只把 FactorSpec 挂到函数的 `_factor_spec` 上，导入模块不写库。
本模块负责收集这些标记，再由 `LocalFactorEngine.register()` 显式落库，
因此 bootstrap 可重复执行：定义未变时跳过，不升版本。
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from psycopg.connection import Connection

from quant.factor.engine import LocalFactorEngine
from quant.factor.registry import FactorSpec, list_factors

FACTOR_PACKAGE = "quant.factor.factors"


@dataclass
class BootstrapReport:
    """一次 bootstrap 的注册/更新/跳过清单。"""

    discovered: int = 0
    registered: list[str] = field(default_factory=list)
    updated: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "discovered": self.discovered,
            "registered": list(self.registered),
            "updated": [dict(item) for item in self.updated],
            "skipped": list(self.skipped),
        }


def discover_factor_specs(package: str = FACTOR_PACKAGE) -> list[FactorSpec]:
    """导入包内全部模块，收集带 `_factor_spec` 的函数（按名去重）。"""
    pkg = importlib.import_module(package)
    specs: dict[str, FactorSpec] = {}
    for info in pkgutil.iter_modules(pkg.__path__):
        if info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{package}.{info.name}")
        for attr in vars(module).values():
            spec = getattr(attr, "_factor_spec", None)
            if not isinstance(spec, FactorSpec):
                continue
            if spec.name in specs:
                raise ValueError(f"因子名重复：{spec.name!r} 同时出现在多个模块")
            specs[spec.name] = spec
    return sorted(specs.values(), key=lambda item: item.name)


def _ensure_importable(spec: FactorSpec) -> None:
    module_path, _, func_attr = spec.func_name.rpartition(".")
    if not module_path:
        raise ValueError(f"{spec.name}: func_name 格式错误 {spec.func_name!r}")
    module = importlib.import_module(module_path)
    func = getattr(module, func_attr, None)
    if not callable(func):
        raise ValueError(f"{spec.name}: func_name 不可导入 {spec.func_name!r}")
    attached = getattr(func, "_factor_spec", None)
    if isinstance(attached, FactorSpec) and attached.name != spec.name:
        raise ValueError(f"{spec.name}: func_name 指向的因子名为 {attached.name!r}")


def plan_bootstrap(
    existing: Iterable[FactorSpec],
    specs: Iterable[FactorSpec],
) -> tuple[list[FactorSpec], list[FactorSpec], list[str]]:
    """对比注册表，返回 (新增, 需更新, 跳过) 三个清单。

    status 不参与对比：自动降权会把库里的 active 改成 review/retired，
    若按装饰器默认值算差异，每次 bootstrap 都会把这些因子判成「有变更」。
    """
    prior = {item.name: item for item in existing}
    to_register: list[FactorSpec] = []
    to_update: list[FactorSpec] = []
    skipped: list[str] = []
    for spec in specs:
        old = prior.get(spec.name)
        if old is None:
            to_register.append(spec)
            continue
        defined_changed = (
            old.params != spec.params
            or old.preprocess != spec.preprocess
            or old.func_name != spec.func_name
        )
        meta_changed = (
            old.category != spec.category
            or old.display_name != spec.display_name
            or old.description != spec.description
            or old.metadata != spec.metadata
        )
        if defined_changed or meta_changed:
            to_update.append(spec)
        else:
            skipped.append(spec.name)
    return to_register, to_update, skipped


def bootstrap_factors(
    conn: Connection,
    specs: Iterable[FactorSpec] | None = None,
) -> BootstrapReport:
    """把因子包中的全部标记注册进 factor_registry（幂等）。"""
    resolved = list(specs) if specs is not None else discover_factor_specs()
    for spec in resolved:
        _ensure_importable(spec)

    to_register, to_update, skipped = plan_bootstrap(list_factors(conn), resolved)
    engine = LocalFactorEngine(conn)
    report = BootstrapReport(discovered=len(resolved), skipped=skipped)
    for spec in to_register:
        engine.register(spec)
        report.registered.append(spec.name)
    for spec in to_update:
        factor_id = engine.register(spec)
        report.updated.append({"name": spec.name, "factor_id": factor_id})
    return report
