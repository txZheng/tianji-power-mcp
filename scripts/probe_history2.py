#!/usr/bin/env python3
"""天机历史 API 第二订阅 hist_sub_id2 联调探针（纯 stdlib，最多 2 次真实调用）。

用法示例：
    python scripts/probe_history2.py --call 1 --dry-run
    python scripts/probe_history2.py --call 1 --label call1_hists2
    python scripts/probe_history2.py --call 2 --t-res 15min --fcst-hours 0 --fcst-days 1

安全约束：
  * 只允许 GET https://api.tjweather.com/v2/history/point；脚本内断言 endpoint。
  * 本探针独立硬上限 2 次（计数在系统临时目录，不在仓库内落盘）。
  * 每次运行只发 1 次请求；不重试、不回退、不调用预报端点。
  * 完整响应写到系统临时目录，写入前把凭据字符串替换为 <MASKED>；
    终端输出只显示 key/sub 前 4 位，且打印响应片段前同样脱敏。
  * 不触碰现有 client.py 的 JSONL 额度台账（预期旁路行为）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ENDPOINT_PATH = "/v2/history/point"
DEFAULT_BASE_URL = "https://api.tjweather.com/v2"
MAX_TOTAL_CALLS = 2
# 与首轮探针使用不同的计数文件/原始目录，互不干扰。
COUNTER = Path(tempfile.gettempdir()) / "tjw_history_probe2_call_count.json"
RAW_DIR = Path(tempfile.gettempdir()) / "tjw_history_probe2_raw"

# 两套默认参数；Call 2 的具体参数按 Call 1 结果通过命令行覆盖。
CALL_DEFAULTS = {
    1: {
        "loc": "112.55,37.87",
        "base_time": "2026120308",
        "fcst_days": 1,
        "fcst_hours": 8,
        "t_res": "1h",
        "tz": 8,
        "fields": "t2m,ws100m,ssrd,cldt,prei",
        "sub_key": "hist_sub_id2",
    },
    2: {
        "loc": "112.55,37.87",
        "base_time": "2026120308",
        "fcst_days": 1,
        "fcst_hours": 0,
        "t_res": "15min",
        "tz": 8,
        "fields": "t2m,ws100m,ssrd,cldt,prei",
        "sub_key": "hist_sub_id2",
    },
}


def discover_credential_file() -> Path | None:
    """复刻 config.py 的候选顺序：TJW_CREDENTIAL_FILE → 包目录向上 8 层 → cwd。"""
    override = os.environ.get("TJW_CREDENTIAL_FILE")
    bases = ([Path(override).expanduser()] if override else [])
    if not override:
        here = Path(__file__).resolve().parent.parent / "src" / "tianji_power_mcp"
        cur = here
        for _ in range(8):
            bases.append(cur)
            if cur.parent == cur:
                break
            cur = cur.parent
        bases.append(Path.cwd())
    for base in bases:
        cand = base / ".tjweather-rc"
        if cand.is_file():
            return cand
    return None


def load_credentials(sub_key: str) -> tuple[str, str, str]:
    """返回 (api_key, subscription_id, 脱敏描述)。环境变量优先。"""
    key = os.environ.get("TJW_API_KEY", "")
    sub = os.environ.get("TJW_SUBSCRIPTION_ID", "")
    source = "env:TJW_API_KEY/TJW_SUBSCRIPTION_ID" if key and sub else ""
    if not (key and sub):
        cred = discover_credential_file()
        if cred is None:
            raise RuntimeError("未找到凭据文件，且环境变量不完整")
        values: dict[str, str] = {}
        for raw in cred.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip('"').strip("'")
        if not key:
            key = values.get("TJW_API_KEY") or values.get("TIANJI_API_KEY") or ""
        if not sub:
            for name in (sub_key, "real_sub_id", "TIANJI_SUBSCRIPTION_ID"):
                if values.get(name):
                    sub = values[name]
                    source = f"rc:{cred.name}:{name}"
                    break
        if not key or not sub:
            raise RuntimeError("凭据文件中缺少 TJW_API_KEY 或可用的 subscriptionId")
    masked = f"key={key[:4]}*** sub={sub[:4]}*** ({source})"
    return key, sub, masked


def mask_text(text: str, secret: tuple[str, str]) -> str:
    out = text
    for value in secret:
        if value:
            out = out.replace(value, "<MASKED>")
    return out


def budget() -> dict:
    if COUNTER.is_file():
        try:
            return json.loads(COUNTER.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"count": 0, "calls": []}
    return {"count": 0, "calls": []}


def store_raw(label: str, text: str, secret: tuple[str, str]) -> Path:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    path = RAW_DIR / f"{label}.txt"
    path.write_text(mask_text(text, secret), encoding="utf-8")
    return path


def _time_values(row: dict) -> list:
    return [v for k, v in row.items() if "time" in k.lower()]


def summarize(payload: object, requested: list[str], secret: tuple[str, str]) -> None:
    print("top-level keys:", sorted(payload) if isinstance(payload, dict) else type(payload).__name__)
    if not isinstance(payload, dict):
        return
    print("code:", payload.get("code"), "| message:", mask_text(str(payload.get("message")), secret))
    data = payload.get("data")
    if not isinstance(data, dict):
        print("data is not a dict:", type(data).__name__, mask_text(repr(data)[:500], secret))
        return
    print("data keys:", sorted(data))
    print("data.units:", mask_text(json.dumps(data.get("units"), ensure_ascii=False, sort_keys=True), secret))
    print("data.time_init:", data.get("time_init"))
    rows = data.get("data")
    if not isinstance(rows, list):
        print("data.data is not a list:", type(rows).__name__, mask_text(repr(rows)[:500], secret))
        return
    print("row count:", len(rows))
    if rows:
        print("first row:", mask_text(json.dumps(rows[0], ensure_ascii=False, sort_keys=True), secret))
        print("last row:", mask_text(json.dumps(rows[-1], ensure_ascii=False, sort_keys=True), secret))
        for row in (rows[0], rows[len(rows) // 2], rows[-1]):
            print("  sample time fields:", _time_values(row))
        # 全量时间边界（行数不多时逐条列出，便于反推起始时刻与步长）
        if len(rows) <= 160:
            times = []
            for row in rows:
                tv = _time_values(row)
                if tv:
                    times.append(tv[0])
            print("all time values:", times)
    returned: set[str] = set()
    for row in rows[:200]:
        returned.update(row)
    print("field keys seen in rows:", sorted(returned))
    print("requested but absent:", sorted(set(requested) - returned))
    print("extra not requested:", sorted(returned - set(requested)))
    units = data.get("units")
    if isinstance(units, dict):
        print("units keys not requested:", sorted(set(units) - set(requested)))
    # 关注要素的实际数值形态（不越界解读）
    for field in ("prei", "cldt", "ssrd", "t2m", "ws100m"):
        vals = []
        for row in rows:
            if field in row and row[field] is not None:
                vals.append(row[field])
        if vals:
            nums = [v for v in vals if isinstance(v, (int, float))]
            print(
                f"{field}: n={len(vals)}",
                f"min={min(nums) if nums else 'n/a'}",
                f"max={max(nums) if nums else 'n/a'}",
                f"nonzero={sum(1 for v in nums if v != 0)}",
                f"samples={vals[:12]}",
            )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--call", type=int, required=True, choices=(1, 2), help="本次是第几次调用")
    ap.add_argument("--label", default="", help="响应原始文件名标签")
    ap.add_argument("--loc", default="")
    ap.add_argument("--base-time", dest="base_time", default="")
    ap.add_argument("--fcst-days", type=int, default=0)
    ap.add_argument("--fcst-hours", type=int, default=0)
    ap.add_argument("--t-res", dest="t_res", default="")
    ap.add_argument("--tz", type=int, default=0)
    ap.add_argument("--fields", default="")
    ap.add_argument("--time-start", dest="time_start", default="")
    ap.add_argument("--time-end", dest="time_end", default="")
    ap.add_argument("--sub-key", dest="sub_key", default="", help="从 rc 取哪个 subscriptionId")
    ap.add_argument("--dry-run", action="store_true", help="只打印将发的参数，不联网")
    args = ap.parse_args()

    defaults = CALL_DEFAULTS[args.call]
    loc = args.loc or defaults["loc"]
    base = args.base_time or defaults["base_time"]
    days = args.fcst_days or defaults["fcst_days"]
    hours = args.fcst_hours if args.fcst_hours else defaults["fcst_hours"]
    t_res = args.t_res or defaults["t_res"]
    tz = args.tz or defaults["tz"]
    fields = args.fields or defaults["fields"]
    sub_key = args.sub_key or defaults["sub_key"]

    params: dict[str, object] = {
        "key": "<from credential>",
        "subscriptionId": f"<from credential:{sub_key}>",
        "loc": loc,
        "baseTime": base,
        "fcst_days": days,
        "fcst_hours": hours,
        "t_res": t_res,
        "tz": tz,
        "fields": fields,
    }
    if args.time_start:
        params["timeStart"] = args.time_start
    if args.time_end:
        params["timeEnd"] = args.time_end
    label = args.label or f"call{args.call}"

    key, sub, masked = load_credentials(sub_key)
    print("credentials:", masked)
    print("params:", json.dumps(params, ensure_ascii=False, sort_keys=True))
    if args.dry_run:
        print("dry-run: 未发起网络请求")
        return 0

    state = budget()
    print("prior real calls (probe2):", state["count"])
    if state["count"] >= MAX_TOTAL_CALLS:
        print("STOP: 已达 2 次真实调用硬上限，拒绝再发请求")
        return 3

    base_url = os.environ.get("TJW_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    # 预报 base_url 已含 /v2；历史端点路径也以 /v2 开头，避免拼出 /v2/v2。
    if base_url.endswith("/v2"):
        base_url = base_url[:-3]
    url = f"{base_url}{ENDPOINT_PATH}"
    assert urllib.parse.urlparse(url).path == ENDPOINT_PATH, "endpoint path 校验失败"
    assert url == "https://api.tjweather.com/v2/history/point", "只允许历史端点"
    query = urllib.parse.urlencode({
        "key": key,
        "subscriptionId": sub,
        "loc": loc,
        "baseTime": base,
        "fcst_days": days,
        "fcst_hours": hours,
        "t_res": t_res,
        "tz": tz,
        "fields": fields,
        **({"timeStart": args.time_start} if args.time_start else {}),
        **({"timeEnd": args.time_end} if args.time_end else {}),
    })
    request = urllib.request.Request(
        f"{url}?{query}", headers={"Accept": "application/json"}, method="GET"
    )
    print("request path:", urllib.parse.urlparse(request.full_url).path, "(query 已省略)")

    # 在发请求前落计数，防止意外重跑超限。
    state["count"] += 1
    state.setdefault("calls", []).append(label)
    COUNTER.parent.mkdir(parents=True, exist_ok=True)
    COUNTER.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    secret = (key, sub)
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            status = response.status
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        path = store_raw(label, body, secret)
        print("HTTPError:", exc.code, exc.reason)
        print("raw saved:", path)
        print("body[:800]:", mask_text(body[:800], secret))
        return 2
    except urllib.error.URLError as exc:
        print("URLError:", mask_text(str(exc.reason), secret))
        return 2

    path = store_raw(label, body, secret)
    print("HTTP status:", status, "| raw saved:", path)
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        print("JSON 解析失败:", exc)
        print("body[:800]:", mask_text(body[:800], secret))
        return 2
    summarize(payload, [f.strip() for f in fields.split(",") if f.strip()], secret)
    return 0


if __name__ == "__main__":
    sys.exit(main())
