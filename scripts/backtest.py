"""回测 harness 默认离线档：本地 fixture → 策略纯函数 → 小时口径对账 → JSON + markdown。

用法（仓库根执行）：
    .venv/bin/python scripts/backtest.py --cases tests/fixtures/backtest_cases.json
    .venv/bin/python scripts/backtest.py --cases tests/fixtures/backtest_cases.json --out <仓库内目录>

默认只读 fixture、结果打印 stdout；--out 只写仓库内指定目录，绝不写运行目录。
零联网、零额度；不读凭据、不做真实 API 请求。可选的真实历史回测档本版**只留接口说明、未实现**：
若将来启用，须经 `get_history` 按历史日期/起报时次取数，按链接调用次数计费，
且**每次真实调用需用户按次授权**、结果落盘复用；本脚本当前不包含任何网络代码。

口径（docs/TRADING_DESIGN.md §6.2）：
- 偏差考核对账一律按小时口径；15min 输入行先聚合到小时（电量求和、气象字段阶跃保持取首行）。
- 96 点亚小时形态只作参考输出并强制标注「插值重建」，不参与考核对账。
- 结论只描述"在该样本上的计算结果"；不输出胜率、不做参数寻优、不声称策略有效性。
- 实况缺失以 P50 作代理并标 `actual_proxy: true`；按构造偏差为 0，不得据此判断策略效果。
- 指标按 rulebook_version 分组、按来源（fixture / history）分列，不混算。
- 规则版本/文件缺失 → 该期 `rulebook_gaps` 并跳过，不静默用当前规则回填。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tianji_power_mcp import rulebook, strategy  # noqa: E402
from tianji_power_mcp.derive import parse_iso_datetime  # noqa: E402
from tianji_power_mcp.window import CST  # noqa: E402

DEFAULT_CASES = ROOT / "tests" / "fixtures" / "backtest_cases.json"
QUANTILES = ("p10", "p50", "p90")
LIMITS = [
    "结论仅描述在该样本上的计算结果（离线 fixture）；不输出胜率、不做参数寻优、不声称策略有效性",
    "偏差考核对账按小时口径；15min 输入先聚合到小时；96 点亚小时形态仅作参考并标注「插值重建」",
    "实况缺失以 P50 作代理并标 actual_proxy: true；代理样本偏差按构造为 0，不得据此判断策略效果",
    "规则与系数全部占位待核对；电费为估算非结算值，不可用于正式申报",
    "指标按 rulebook_version 分组、按来源（fixture / history）分列、不混算；真实历史档本版未实现",
]
DISCLAIMER = (
    "理论出力为演示模型，非功率预测；申报参考基于占位规则，不可用于正式申报，"
    "须以交易中心正式规则为准。回测电费为估算非结算值，仅描述该样本上的计算结果。"
)


def _r(value: float | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def _hour_stamp(stamp: str) -> str:
    """把行时刻归一到整点（东八区），CI 3.10 用 derive.parse_iso_datetime 解析。"""
    return parse_iso_datetime(stamp).astimezone(CST).replace(
        minute=0, second=0, microsecond=0
    ).isoformat(timespec="minutes")


def aggregate_to_hourly(
    rows: list[dict[str, Any]], actual_field: str, t_res: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """按小时聚合：电量字段求和，气象字段阶跃保持（取该小时首行）。纯函数。"""
    buckets: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get("time"), str):
            raise ValueError(f"第 {index} 行缺少合法 time，无法按小时聚合")
        key = _hour_stamp(row["time"])
        bucket = buckets.setdefault(
            key, {"first": dict(row), "actual": 0.0, "has_actual": False, "source_rows": 0}
        )
        bucket["source_rows"] += 1
        if actual_field and row.get(actual_field) is not None:
            bucket["actual"] += float(row[actual_field])
            bucket["has_actual"] = True
    hourly: list[dict[str, Any]] = []
    for key in sorted(buckets):
        bucket = buckets[key]
        row = dict(bucket["first"])
        row["time"] = key
        hourly.append(
            {
                "row": row,
                "actual": bucket["actual"] if bucket["has_actual"] else None,
                "source_rows": bucket["source_rows"],
            }
        )
    meta = {"input_rows": len(rows), "hourly_rows": len(hourly), "resolution": t_res}
    return hourly, meta


def resolve_rulebook(
    period: dict[str, Any], case: dict[str, Any], as_of: str
) -> tuple[rulebook.Rulebook | None, list[str]]:
    """解析该期规则快照；缺失/加载失败/版本不符 → 返回缺口，调用方跳过该期。"""
    gaps: list[str] = []
    version = str(period.get("rulebook_version") or "").strip()
    mapping = case.get("rulebook_files") or {}
    if not version:
        return None, ["rulebook_version 缺失：跳过该期（不回填当前规则）"]
    if version not in mapping:
        return None, [f"rulebook_version={version} 未在 case.rulebook_files 注册：跳过该期（不回填当前规则）"]
    target = Path(str(mapping[version]))
    if not target.is_absolute():
        target = ROOT / target
    if not target.is_file():
        return None, [f"rulebook_version={version} 的规则文件不存在：{target.name}：跳过该期"]
    try:
        rb = rulebook.load("shanxi", path=target, today=as_of)
    except rulebook.RulebookError as exc:
        return None, [f"规则文件加载失败（{exc}）：跳过该期"]
    if rb.rulebook_version != version:
        return None, [f"规则版本不匹配（请求 {version}，文件为 {rb.rulebook_version}）：跳过该期"]
    if rb.rulebook_gaps:
        return None, [f"规则缺口（{', '.join(rb.rulebook_gaps)}）：跳过该期"]
    return rb, gaps


def run_period(
    case: dict[str, Any],
    period: dict[str, Any],
    rb: rulebook.Rulebook,
    as_of: str,
) -> dict[str, Any]:
    """一期：调用 strategy 纯函数得 P10/P50/P90 与 Q_dec，再按小时对账。"""
    quantile = str(case.get("declared_quantile") or "p50")
    rows = period.get("rows") or []
    actual_field = str(period.get("actual_field") or "")
    t_res = str(period.get("t_res") or "1h")
    hourly, agg_meta = aggregate_to_hourly(rows, actual_field, t_res)

    deviation = rb.data.get("deviation", {}) or {}
    band = float(deviation.get("tolerance_band_pct", 0.0)) / 100.0
    charge_rule = deviation.get("excess_charge", {}) or {}
    run_init = period.get("run_init")

    def charge(excess: float) -> float:
        return float(strategy.estimate_excess_charge(excess, charge_rule) or 0.0)

    details: list[dict[str, Any]] = []
    proxy_hours = 0
    abs_sum = over_count = charge_sum = baseline_sum = 0.0
    for item in hourly:
        computed = strategy.build_strategy(
            [item["row"]], rb, declared_quantile=quantile, time_init=run_init, step_hours=1.0
        )
        segment = computed["segments"][0] if computed["segments"] else {}
        q_dec = float(segment.get("declared_energy_mwh", 0.0))
        p50 = float(segment.get("p50_energy_mwh", 0.0))
        if item["actual"] is None:
            actual, proxy = p50, True
            proxy_hours += 1
        else:
            actual, proxy = float(item["actual"]), False
        dev = actual - q_dec
        excess = max(0.0, abs(dev) - band * q_dec)
        fee = charge(excess)
        base_excess = max(0.0, abs(actual - p50) - band * p50)
        base_fee = charge(base_excess)
        abs_sum += abs(dev)
        over_count += 1 if excess > 0 else 0
        charge_sum += fee
        baseline_sum += base_fee
        details.append(
            {
                "time": item["row"]["time"],
                "source_rows": item["source_rows"],
                "p10_mwh": segment.get("p10_energy_mwh"),
                "p50_mwh": segment.get("p50_energy_mwh"),
                "p90_mwh": segment.get("p90_energy_mwh"),
                "declared_mwh": _r(q_dec),
                "band_lower_mwh": segment.get("band_lower_mwh"),
                "band_upper_mwh": segment.get("band_upper_mwh"),
                "actual_mwh": _r(actual),
                "actual_proxy": proxy,
                "deviation_mwh": _r(dev),
                "abs_deviation_mwh": _r(abs(dev)),
                "excess_mwh": _r(excess),
                "charge_yuan": _r(fee, 2),
                "baseline_charge_yuan": _r(base_fee, 2),
            }
        )

    summary = strategy.build_strategy(
        [item["row"] for item in hourly], rb, declared_quantile=quantile,
        time_init=run_init, step_hours=1.0,
    )
    hours = len(details)
    data_gaps = list(summary["data_gaps"])
    if proxy_hours:
        data_gaps.append(
            f"{proxy_hours} 小时实况缺失，以 P50 作代理（actual_proxy: true）；"
            "代理样本偏差按构造为 0，不得据此判断策略效果"
        )
    subhourly = None
    if t_res == "15min":
        subhourly = {
            "mark": "插值重建（非原生 15min 数据）",
            "input_rows": agg_meta["input_rows"],
            "hourly_rows": agg_meta["hourly_rows"],
            "used_for_reconciliation": False,
            "note": "96 点亚小时形态仅作参考；小时口径对账为准，不得当作原生 15min 数据使用",
        }
    return {
        "case_id": case.get("case_id"),
        "period_id": period.get("period_id"),
        "source": case.get("source"),
        "run_init": run_init,
        "rulebook_version": rb.rulebook_version,
        "status": "ok",
        "rulebook_gaps": list(summary["rulebook_gaps"]),
        "data_gaps": data_gaps,
        "declared_quantile": quantile,
        "aggregation": agg_meta,
        "strategy": {
            "daily": summary["daily"],
            "content_hash": summary["content_hash"],
            "judgements": summary["judgements"],
            "quantile_caveat": summary["quantile_caveat"],
            "disclaimer": summary["disclaimer"],
        },
        "hourly": details,
        "metrics": {
            "hours": hours,
            "actual_proxy_hours": proxy_hours,
            "avg_absolute_deviation_mwh": _r(abs_sum / hours) if hours else None,
            "over_band_rate": _r(over_count / hours) if hours else None,
            "charge_estimate_yuan": _r(charge_sum, 2),
            "p50_baseline_charge_yuan": _r(baseline_sum, 2),
            "charge_delta_vs_p50_baseline_yuan": _r(charge_sum - baseline_sum, 2),
        },
        "subhourly_reference": subhourly,
    }


def evaluate(cases_path: str | Path = DEFAULT_CASES) -> dict[str, Any]:
    """纯离线：载入 case → 逐期对账 → 按规则版本与来源分组统计。"""
    path = Path(cases_path)
    if not path.is_absolute():
        path = ROOT / path
    document = json.loads(path.read_text(encoding="utf-8"))
    as_of = str(document.get("as_of") or "2026-12-05")
    cases_out: list[dict[str, Any]] = []
    raw_groups: dict[tuple[str, str], dict[str, Any]] = {}

    for case in document.get("cases") or []:
        quantile = str(case.get("declared_quantile") or "p50")
        if quantile not in QUANTILES:
            raise ValueError(f"declared_quantile 只能是 {'/'.join(QUANTILES)}，收到 {quantile!r}")
        source = str(case.get("source") or "fixture")
        periods_out: list[dict[str, Any]] = []
        for period in case.get("periods") or []:
            rb, gaps = resolve_rulebook(period, case, as_of)
            if rb is None:
                periods_out.append(
                    {
                        "case_id": case.get("case_id"),
                        "period_id": period.get("period_id"),
                        "source": source,
                        "run_init": period.get("run_init"),
                        "rulebook_version": period.get("rulebook_version"),
                        "status": "skipped",
                        "rulebook_gaps": gaps,
                        "data_gaps": [],
                        "reason": "规则版本/文件缺失或不可用，整期跳过；不回填当前规则",
                    }
                )
                continue
            result = run_period(case, period, rb, as_of)
            periods_out.append(result)
            key = (source, rb.rulebook_version)
            group = raw_groups.setdefault(
                key,
                {"cases": set(), "periods": 0, "hours": 0, "proxy": 0,
                 "abs_sum": 0.0, "over": 0, "fee": 0.0, "base": 0.0},
            )
            metrics = result["metrics"]
            group["cases"].add(str(case.get("case_id")))
            group["periods"] += 1
            group["hours"] += int(metrics["hours"])
            group["proxy"] += int(metrics["actual_proxy_hours"])
            group["abs_sum"] += float(metrics["avg_absolute_deviation_mwh"] or 0.0) * int(metrics["hours"])
            group["over"] += round(float(metrics["over_band_rate"] or 0.0) * int(metrics["hours"]))
            group["fee"] += float(metrics["charge_estimate_yuan"] or 0.0)
            group["base"] += float(metrics["p50_baseline_charge_yuan"] or 0.0)
        cases_out.append(
            {
                "case_id": case.get("case_id"),
                "source": source,
                "declared_quantile": quantile,
                "periods": periods_out,
            }
        )

    groups: list[dict[str, Any]] = []
    for (source, version), group in sorted(raw_groups.items()):
        hours = group["hours"]
        groups.append(
            {
                "source": source,
                "rulebook_version": version,
                "cases": len(group["cases"]),
                "periods": group["periods"],
                "hours": hours,
                "actual_proxy_hours": group["proxy"],
                "avg_absolute_deviation_mwh": _r(group["abs_sum"] / hours) if hours else None,
                "over_band_rate": _r(group["over"] / hours) if hours else None,
                "charge_estimate_yuan": _r(group["fee"], 2),
                "p50_baseline_charge_yuan": _r(group["base"], 2),
                "charge_delta_vs_p50_baseline_yuan": _r(group["fee"] - group["base"], 2),
            }
        )
    try:
        rel_path = str(path.relative_to(ROOT))
    except ValueError:
        rel_path = str(path)
    return {
        "format_version": 1,
        "profile": "backtest_offline",
        "case_file": rel_path,
        "as_of": as_of,
        "reconciliation_granularity": "hourly",
        "cases": cases_out,
        "groups": groups,
        "limits": LIMITS,
        "disclaimer": DISCLAIMER,
    }


def render_markdown(payload: dict[str, Any]) -> str:
    """由结构化结果渲染人读摘要；不含墙钟，同一输入字节稳定。"""
    lines = [
        "# 回测摘要（默认离线档）",
        "",
        f"- case 文件：`{payload['case_file']}`；规则基准日（as_of）：{payload['as_of']}",
        "- 数据来源：fixture（零联网、零额度）；对账粒度：小时口径（15min 输入先聚合到小时）",
        "- 结论边界：仅描述在该样本上的计算结果；估算非结算值；不输出胜率类宣传指标；不做参数寻优；不声称策略有效性",
        f"- 免责：{payload['disclaimer']}",
        "",
        "## 分组指标（按 rulebook_version × 来源分列，不混算）",
        "",
        "| 来源 | rulebook_version | case 数 | 期数 | 小时数 | 实况代理小时 | 平均绝对偏差(MWh) | 超带率 | 估算电费(元) | P50 全额申报基准(元) | 与基准差额(元) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for group in payload["groups"]:
        lines.append(
            "| {source} | {version} | {cases} | {periods} | {hours} | {proxy} | {abs_dev:.4f} | {rate:.4f} | {fee:.2f} | {base:.2f} | {delta:.2f} |".format(
                source=group["source"], version=group["rulebook_version"],
                cases=group["cases"], periods=group["periods"], hours=group["hours"],
                proxy=group["actual_proxy_hours"],
                abs_dev=group["avg_absolute_deviation_mwh"] or 0.0,
                rate=group["over_band_rate"] or 0.0,
                fee=group["charge_estimate_yuan"] or 0.0,
                base=group["p50_baseline_charge_yuan"] or 0.0,
                delta=group["charge_delta_vs_p50_baseline_yuan"] or 0.0,
            )
        )
    lines += ["", "## 各期结果", "", "| case | 期次 | 规则版本 | 状态 | 小时数 | 实况代理小时 | 平均绝对偏差(MWh) | 超带率 | 估算电费(元) | 与基准差额(元) |", "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    skipped: list[str] = []
    subhourly_notes: list[str] = []
    for case in payload["cases"]:
        for period in case["periods"]:
            version = str(period.get("rulebook_version") or "—")
            if period["status"] == "skipped":
                skipped.append(f"- {period['case_id']} / {period['period_id']}：{'; '.join(period['rulebook_gaps'])}")
                lines.append(f"| {period['case_id']} | {period['period_id']} | {version} | skipped | — | — | — | — | — | — |")
                continue
            metrics = period["metrics"]
            lines.append(
                "| {cid} | {pid} | {ver} | {status} | {hours} | {proxy} | {abs_dev:.4f} | {rate:.4f} | {fee:.2f} | {delta:.2f} |".format(
                    cid=period["case_id"], pid=period["period_id"], ver=version,
                    status=period["status"], hours=metrics["hours"],
                    proxy=metrics["actual_proxy_hours"],
                    abs_dev=metrics["avg_absolute_deviation_mwh"] or 0.0,
                    rate=metrics["over_band_rate"] or 0.0,
                    fee=metrics["charge_estimate_yuan"] or 0.0,
                    delta=metrics["charge_delta_vs_p50_baseline_yuan"] or 0.0,
                )
            )
            if period["metrics"]["actual_proxy_hours"]:
                subhourly_notes.append(
                    f"- {period['case_id']} / {period['period_id']}：{period['metrics']['actual_proxy_hours']} 小时实况缺失，"
                    "以 P50 作代理（actual_proxy: true）；按构造偏差为 0，不得据此判断策略效果"
                )
            sub = period.get("subhourly_reference")
            if sub:
                subhourly_notes.append(
                    f"- {period['case_id']} / {period['period_id']}：15min 输入 {sub['input_rows']} 行聚合为 "
                    f"{sub['hourly_rows']} 小时；亚小时形态标注「{sub['mark']}」，仅作参考、不参与考核对账"
                )
    lines += ["", "## 缺口与口径说明", ""]
    lines += skipped or ["- 无跳过的期次"]
    lines += subhourly_notes or ["- 无实况代理或亚小时参考"]
    lines += ["", "## 口径红线", ""] + [f"- {limit}" for limit in payload["limits"]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="回测 harness 默认离线档（零联网、零额度）")
    parser.add_argument("--cases", default=str(DEFAULT_CASES), help="离线 case JSON（相对仓库根）")
    parser.add_argument("--out", default=None, help="输出目录（必须在仓库内）；不填则打印 stdout")
    args = parser.parse_args(argv)
    payload = evaluate(args.cases)
    markdown = render_markdown(payload)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    if args.out is None:
        print(rendered)
        print(markdown)
        return 0
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = Path.cwd() / out_dir
    out_dir = out_dir.resolve()
    if out_dir != ROOT and ROOT not in out_dir.parents:
        print(f"--out 必须在仓库内：{out_dir}", file=sys.stderr)
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "backtest.json").write_text(rendered + "\n", encoding="utf-8")
    (out_dir / "backtest.md").write_text(markdown, encoding="utf-8")
    print(f"已写出：{out_dir / 'backtest.json'}、{out_dir / 'backtest.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
