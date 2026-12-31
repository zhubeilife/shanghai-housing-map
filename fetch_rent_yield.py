#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
用贝壳二手房搜索抓取各板块去重后的租售比样本（可断点续跑）
================================
用法（需要本机装好贝壳 CLI `beike` 并已登录）：

    python3 fetch_rent_yield.py                 # 按重点板块→市区→郊区顺序抓取，写 data/board_rent_yields.json
    python3 fetch_rent_yield.py --limit 30      # 最多新增请求 30 个板块
    python3 fetch_rent_yield.py --from-cache    # 不联网，仅根据现有缓存聚合写出 JSON

说明：
- 仅使用 Python 3 标准库。
- 复用 update_prices.py 的 WorkBuddy 调用方环境清理，避免把会话信息带给贝壳 CLI。
- 按 (年-月) 缓存在 .cache/beike/rent_yield/<年-月>/<区>_<板块>.json。
- 若遇到每日额度用尽（service temporarily unavailable）立即停下并以退出码 2 退出，
  同时把已完成缓存聚合写入 data/board_rent_yields.json。
- 输出 JSON 仅含板块级去重后的数值样本与个数，不含任何小区名或小区 ID（保持脱敏）。
"""
import argparse
import datetime
import json
import os
import re
import statistics
import subprocess
import sys
import time
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from boards import BOARDS  # noqa: E402

OUT = os.path.join(HERE, "data", "board_rent_yields.json")
QUOTA_HINT = "service temporarily unavailable"
AUTH_HINTS = ("invalid cli request", "CLI_UPGRADE_REQUIRED", "版本过低")

_ZONE_PRIORITY = {
    "内环内": 1,
    "内环沿线": 2,
    "内环-中环": 3,
    "中环沿线": 4,
    "中环-外环": 5,
    "外环沿线": 6,
    "外环外": 7,
    "郊环沿线": 8,
    "郊环外": 9,
}

_DIST_RE = re.compile(r"(浦东|黄浦|徐汇|长宁|静安|普陀|虹口|杨浦|闵行|宝山|嘉定|金山|松江|青浦|奉贤|崇明)(?:新区|区)")


def _safe_filename(dist, name):
    return f"{dist}_{name}.json".replace("/", "_").replace(" ", "_")


def _beike_env():
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in (
            "CLAUDE_CODE_ENTRYPOINT",
            "CLAUDECODE",
            "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
            "CODEX_THREAD_ID",
            "BEIKE_RAW_QUERY",
        )
        and "SESSION" not in k.upper()
    }
    env["WORKBUDDY_APP_NAME"] = "workbuddy"
    return env


def _fetch_board(dist, name, cache_path, gap):
    part = name.split("·")[0]
    query = f"{dist}{part} 二手房"
    cmd = ["beike", "buy", "search", "-c", "上海", "-q", query, "--house-type", "second"]
    env = _beike_env()
    for attempt, wait in enumerate((0, 30, 90)):
        time.sleep(gap + wait)
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=env)
        try:
            d = json.loads(p.stdout)
        except ValueError:
            d = {"ok": False, "error": (p.stdout + p.stderr).strip()[-300:]}
        if d.get("ok"):
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            return d["data"], None
        err = str(d.get("error") or "")
        print(f"  {dist}:{name}: {err}", flush=True)
        if QUOTA_HINT in err.lower() or any(h.lower() in err.lower() for h in AUTH_HINTS):
            return None, err
        if attempt >= 2:
            return None, err
    return None, "unknown"


def _iter_summary_blocks(text):
    """稳健提取 <贝壳召回知识> 中的 {"摘要信息": ...} JSON 对象。"""
    dec = json.JSONDecoder()
    idx = 0
    marker = '{"摘要信息":'
    while True:
        pos = text.find(marker, idx)
        if pos < 0:
            # 容忍冒号前后的空白
            m = re.search(r'\{\s*"摘要信息"\s*:', text[idx:])
            if not m:
                break
            pos = idx + m.start()
        try:
            obj, end = dec.raw_decode(text, pos)
            if isinstance(obj, dict) and isinstance(obj.get("摘要信息"), dict):
                yield obj["摘要信息"]
            idx = end
        except ValueError:
            idx = pos + 6


def parse_board_yields(text, dist):
    """从贝壳二手房搜索返回文本中提取本区去重小区租售比（% 数值列表）。"""
    by_resblock = defaultdict(list)
    for s in _iter_summary_blocks(text):
        info = str(s.get("小区信息", ""))
        where = str(s.get("区位交通", "")) + " " + info + " " + str(s.get("房源标题", ""))
        # 过滤明确指向其他区的召回房源
        m_dist = _DIST_RE.search(str(s.get("区位交通", "")) or info)
        if m_dist and m_dist.group(1) != dist:
            continue
        m_id = re.search(r"小区ID[:：](\d+)", info)
        m_ry = re.search(r"租售比([\d.]+)%", info)
        if not m_id or not m_ry:
            continue
        try:
            val = float(m_ry.group(1))
        except ValueError:
            continue
        if not (0.3 <= val <= 10.0):
            continue
        # 若区位交通为空但小区信息明确标了别的区，也过滤
        if not m_dist:
            other = _DIST_RE.search(where)
            if other and other.group(1) != dist:
                continue
        by_resblock[m_id.group(1)].append(val)
    return sorted(round(statistics.median(vs), 2) for vs in by_resblock.values())


def ordered_boards(major_first=True):
    items = list(BOARDS)
    if major_first:
        items.sort(key=lambda b: (0 if b[6] else 1, _ZONE_PRIORITY.get(b[7], 99), b[1], b[0]))
    return items


def aggregate_cache(cache_dir, month, min_n):
    boards_out = {}
    fetched = 0
    for name, dist, *_ in BOARDS:
        path = os.path.join(cache_dir, _safe_filename(dist, name))
        if not os.path.exists(path):
            continue
        fetched += 1
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        vals = parse_board_yields(raw.get("data", ""), dist)
        if vals:
            boards_out[f"{dist}:{name}"] = {"n": len(vals), "values": vals}
    qualified = sum(1 for v in boards_out.values() if v["n"] >= min_n)
    return {
        "meta": {
            "month": month,
            "source": "beike:buy search",
            "fetched_boards": fetched,
            "qualified_boards": qualified,
            "total_boards": len(BOARDS),
            "min_n": min_n,
        },
        "boards": boards_out,
    }


def write_output(payload, out_path=OUT):
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--month", default=datetime.date.today().strftime("%Y-%m"), help="缓存月份与 meta.month，默认本月")
    ap.add_argument("--gap", type=float, default=8, help="两次贝壳请求的间隔秒数，默认 8")
    ap.add_argument("--limit", type=int, default=0, help="本次最多新增请求多少个板块（0 表示不限）")
    ap.add_argument("--min-n", type=int, default=3, help="统计 qualified_boards 的最少去重小区数，默认 3")
    ap.add_argument("--no-major-first", action="store_true", help="按 boards.py 原顺序抓取（默认重点板块优先）")
    ap.add_argument("--from-cache", action="store_true", help="不联网，仅从已有缓存聚合输出")
    a = ap.parse_args()

    cache_dir = os.path.join(HERE, ".cache", "beike", "rent_yield", a.month)
    os.makedirs(cache_dir, exist_ok=True)

    exit_code = 0
    if not a.from_cache:
        items = ordered_boards(major_first=not a.no_major_first)
        todo = [b for b in items if not os.path.exists(os.path.join(cache_dir, _safe_filename(b[1], b[0])))]
        if a.limit > 0:
            todo = todo[: a.limit]
        print(f"贝壳租售比抓取：已缓存 {len(items) - len([b for b in items if not os.path.exists(os.path.join(cache_dir, _safe_filename(b[1], b[0])))])}/{len(items)}，本次拟请求 {len(todo)} 个", flush=True)
        for i, b in enumerate(todo, 1):
            name, dist = b[0], b[1]
            cpath = os.path.join(cache_dir, _safe_filename(dist, name))
            data, err = _fetch_board(dist, name, cpath, a.gap)
            if data is None:
                if err and (QUOTA_HINT in err.lower() or any(h.lower() in err.lower() for h in AUTH_HINTS)):
                    print(f"\n第 {i}/{len(todo)} 个请求触发限额或认证错误（{err}），立即停止并保存已有缓存。", flush=True)
                    exit_code = 2
                    break
                print(f"  跳过 {dist}:{name}（请求失败）", flush=True)
                continue
            vals = parse_board_yields(data, dist)
            print(f"  [{i}/{len(todo)}] {dist}:{name} → 去重小区 {len(vals)} 个" + (f" {vals}" if vals else ""), flush=True)

    payload = aggregate_cache(cache_dir, a.month, a.min_n)
    write_output(payload)
    m = payload["meta"]
    print(
        f"\n已写出 {OUT}：已缓存 {m['fetched_boards']}/{m['total_boards']} 板块，"
        f"有租售比样本 {len(payload['boards'])} 个，达标（n>={a.min_n}）{m['qualified_boards']} 个。"
    )
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
