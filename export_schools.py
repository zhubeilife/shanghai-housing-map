#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
学区对口数据导出（全市，公办小学 + 初中）
================================
用法：

    python3 export_schools.py                 # 默认读 ../shanghai-ai-housing/data/housing.db
    python3 export_schools.py --db /path/to/housing.db
    python3 export_schools.py --district 普陀   # 只刷新已有快照中指定区的记录

从主仓库 shanghai-ai-housing 的数据库读「小区 → 对口学校」预计算结果
（estate_schools 表，由主仓库 `scripts/estates.py schools` 根据各区教育局
招生地段公示算出），按街镇聚合成 data/school_districts.json，供 build_map.py
内联进地图。数据库只读打开，不会改动主仓库。

对口记录优先用招生地段表标注的街镇。由小学推出的初中沿用该小学匹配
的地段街镇。公示遇到多个候选或没有街镇时，再按以下规则定位小区：
  1. estates.street 与 towns.json 的街镇全名（同区）完全一致 → 直接用；
  2. 否则用小区坐标（estate_geo，高德 GCJ-02，先转 WGS-84）做点在多边形判断；
  3. 都不行的小区不进地图（数量在结尾打印）。

输出结构：
  meta  : 来源、年份、街镇数、学校数、小区数等
  towns : { 街镇全名: { "primary": {n, schools:[{name, areas:[{n, note?}]}]},
                        "junior":  {...} } }
  areas 里每条是一个小区；note 标注需要留意的情况：
    部分     对口表该条目标了「（部分）」，小区只有部分楼栋对口
    门牌段   按门牌号段命中，小区可能只有部分门牌在段内
    补充     来自补充公示
    电脑派位  初中属于官方派位范围
    经XX小学 初中由对口小学推出（对口表按小学划初中）
    一贯制直升（推断） 不是正式对口，是一贯制学校的直升推断
"""
import argparse
import json
import math
import os
import re
import sqlite3
import sys
from collections import OrderedDict, defaultdict
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.normpath(os.path.join(HERE, "..", "shanghai-ai-housing", "data", "housing.db"))
OUT = os.path.join(HERE, "data", "school_districts.json")
STAGES = ("primary", "junior")


# ── GCJ-02 → WGS-84（底图和 towns.json 都是 WGS-84）──
_A, _EE = 6378245.0, 0.00669342162296594323


def _tlat(x, y):
    r = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    r += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    r += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    r += (160.0 * math.sin(y / 12.0 * math.pi) + 320 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return r


def _tlng(x, y):
    r = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    r += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    r += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    r += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return r


def gcj2wgs(lng, lat):
    dlat, dlng = _tlat(lng - 105.0, lat - 35.0), _tlng(lng - 105.0, lat - 35.0)
    rad = lat / 180.0 * math.pi
    magic = 1 - _EE * math.sin(rad) ** 2
    sq = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1 - _EE)) / (magic * sq) * math.pi)
    dlng = (dlng * 180.0) / (_A / sq * math.cos(rad) * math.pi)
    return lng - dlng, lat - dlat


def point_in_ring(lng, lat, ring):
    """射线法。ring 顶点格式为 [lat, lng]（与 build_map.py 一致）。"""
    inside = False
    for i in range(len(ring) - 1):
        x1, y1 = ring[i][1], ring[i][0]
        x2, y2 = ring[i + 1][1], ring[i + 1][0]
        if (y1 > lat) != (y2 > lat) and lng < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def note_of(r, primary=None):
    parts = []
    if r["is_inferred"]:
        parts.append("一贯制直升（推断）")
    if r["is_partial"] or (primary and primary["is_partial"]):
        parts.append("部分")
    if r["is_range"] or (primary and primary["is_range"]):
        parts.append("门牌段")
    if r["is_supplement"]:
        parts.append("补充")
    if r["stage"] == "junior" and (r["method_detail"] or "").startswith("电脑派位"):
        parts.append("电脑派位")
    condition = (r["method_detail"] or "").split("；", 1)[0]
    if re.search(r"统筹安排|[东西南北]单元|楼(?:及)?(?:以上|以下)|未在.+就读", condition):
        parts.append(condition)
    if r["via_primary"]:
        parts.append(f"经{r['via_primary']}")
    return " / ".join(parts)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--db", default=DEFAULT_DB, help=f"主仓库数据库（默认 {DEFAULT_DB}）")
    ap.add_argument("--district", help="只刷新指定区，沿用快照中其他区同一年的数据")
    args = ap.parse_args()
    if not os.path.exists(args.db):
        sys.exit(f"找不到主仓库数据库：{args.db}")

    with open(os.path.join(HERE, "data", "towns.json"), encoding="utf-8") as f:
        towns_geo = json.load(f)
    town_by_name = {(t["dist"], t["name"]) for t in towns_geo}
    town_dist = {t["name"]: t["dist"] for t in towns_geo}
    previous = None
    if args.district:
        if args.district not in town_dist.values():
            ap.error(f"未知行政区：{args.district}")
        if not os.path.exists(OUT):
            ap.error("单区更新需要已有全市快照")
        with open(OUT, encoding="utf-8") as f:
            previous = json.load(f)

    def town_name(district, street):
        for name in (street, street.removesuffix("街道") + "路街道" if street.endswith("街道") else ""):
            if (district, name) in town_by_name:
                return name
        if district == "普陀":
            return {"长风街道": "长风新村街道", "曹杨街道": "曹杨新村街道"}.get(street)
        return None

    def locate(lng, lat, district):
        for t in towns_geo:
            if district and t["dist"] != district:
                continue
            if any(point_in_ring(lng, lat, r) for r in t["rings"]):
                return t["name"]
        return None

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    # 小区坐标：优先主来源那条链接的坐标
    geo = {}
    for r in conn.execute(
            "SELECT l.estate_id, g.lng, g.lat, l.match = 'primary' AS pri FROM estate_links l "
            "JOIN estate_geo g ON g.source = l.source AND g.source_key = l.source_key "
            "WHERE g.status = 'ok' AND g.lng IS NOT NULL ORDER BY pri DESC, l.source, l.source_key"):
        geo.setdefault(r["estate_id"], (r["lng"], r["lat"]))

    rows = conn.execute(
        "SELECT es.*, e.name AS estate, e.district AS e_dist, e.street, p.street_osm "
        "FROM estate_schools es JOIN estates e ON e.id = es.estate_id "
        "LEFT JOIN estate_places p ON p.estate_id=e.id AND p.geo_method IN ('geocode','poi') "
        f"WHERE es.stage IN ({','.join('?' * len(STAGES))}) "
        "ORDER BY es.estate_id, es.stage, es.school", STAGES).fetchall()
    years = sorted({r["zone_year"] for r in rows})
    if previous and (years != [previous["meta"]["year"]] or list(STAGES) != previous["meta"]["stages"]):
        ap.error("数据年份或学段已变化，请刷新全市快照")
    # 只有楼号、没有路名或小区名的碎片，无法在地图上指向唯一小区。
    rows = [r for r in rows if not re.fullmatch(r"\d+(?:支弄|弄|号)", r["estate"])
            and (not args.district or r["e_dist"] == args.district)]

    # 旧版主库没有 street 列，仍然可以使用小区街镇或坐标导出。
    official_towns = {}
    if any(col["name"] == "street" for col in conn.execute("PRAGMA table_info(school_zones)")):
        for r in conn.execute(
                "SELECT s.id, s.district, z.year, z.address_range, z.street FROM school_zones z "
                "JOIN schools s ON s.id = z.school_id "
                "WHERE z.street IS NOT NULL AND s.stage IN ('primary', 'junior')"):
            town = town_name(r["district"], r["street"])
            if town:
                official_towns[r["id"], r["year"], r["address_range"]] = town

    def zone_town(r):
        if r is None or r["is_supplement"] or not r["school_id"]:
            return None
        evidence = {(r["school_id"], r["zone_year"], item) for item in json.loads(r["items"] or "[]")}
        towns = {official_towns[key] for key in evidence if key in official_towns}
        return next(iter(towns)) if len(towns) == 1 else None

    primaries = {(r["estate_id"], r["district"], r["school"]): r for r in rows if r["stage"] == "primary"}
    evidence_towns = defaultdict(lambda: defaultdict(set))
    for r in rows:
        if t := zone_town(r):
            evidence_towns[r["estate_id"]][r["stage"]].add(t)

    # 小区 → 兜底街镇
    estate_town, confirmed_town, how = {}, {}, defaultdict(int)
    for r in rows:
        eid = r["estate_id"]
        if eid in estate_town:
            continue
        t = town_name(r["e_dist"], (r["street"] or "").strip())
        position = town_name(r["e_dist"], r["street_osm"] or "")
        pt = evidence_towns[eid].get("primary", set())
        jt = evidence_towns[eid].get("junior", set())
        # 同一住宅在两份招生表各被写到一个不同街镇时，用已有的实际地理位置归组。
        if (r["e_dist"] == "浦东" and len(pt) == len(jt) == 1 and pt != jt
                and position in pt | jt and (not t or t == position)):
            confirmed_town[eid] = position
        if t:
            k = "street"
        elif eid in geo:
            t, k = locate(*gcj2wgs(*geo[eid]), r["e_dist"]), "coord"
        else:
            k = "none"
        estate_town[eid] = t
        how[k if t else "miss"] += 1

    # town → stage → school → estate → note
    agg = defaultdict(lambda: defaultdict(lambda: defaultdict(OrderedDict)))
    located_estates = {}
    for r in rows:
        eid = r["estate_id"]
        primary = primaries.get((r["estate_id"], r["district"], r["via_primary"]))
        official = zone_town(r) or zone_town(primary)
        t = confirmed_town.get(eid) or official or estate_town[eid]
        if not t:
            continue
        located_estates[eid] = r["e_dist"] or town_dist[t]
        note = note_of(r, primary if r["items"] in ("[]", None) else None)
        if official and official != t:
            note = " / ".join(filter(None, (note, f"公示街镇：{official}")))
        school = r["school"]
        if school != "统筹安排" and (r["method_detail"] or "").startswith("统筹安排"):
            note = " / ".join(filter(None, (f"公示列于{school}", note)))
            school = "统筹安排"
        areas = agg[t][r["stage"]][school]
        prev = areas.get(r["estate"])
        if prev is None:
            areas[r["estate"]] = note
        elif note and note not in prev:
            areas[r["estate"]] = " / ".join(x for x in (prev, note) if x)

    out_towns = OrderedDict()
    for t in sorted(agg, key=lambda k: (town_dist.get(k, ""), k)):
        entry = OrderedDict()
        for stage in STAGES:
            sch = agg[t].get(stage)
            if not sch:
                continue
            lst = []
            allocated = sch.get("统筹安排", {})
            for sname, areas in sorted(sch.items(), key=lambda kv: (-len(kv[1]), kv[0])):
                if sname == "统筹安排":
                    continue
                lst.append({"name": sname, "areas": [
                    {"n": n, **({"note": note} if note else {})} for n, note in sorted(areas.items())]})
            entry[stage] = {"n": sum(len(s["areas"]) for s in lst), "schools": lst}
            if allocated:
                entry[stage]["allocation"] = [{"n": n, **({"note": note} if note else {})}
                                              for n, note in sorted(allocated.items())]
        out_towns[t] = entry

    # 各区收录情况：有对口记录并落进街镇的小区 / 主库该区小区总数（各区差异很大，页面上要说清楚）
    total_by_dist = dict(conn.execute(
        "SELECT district, COUNT(*) FROM estates WHERE district IS NOT NULL GROUP BY district").fetchall())
    got_by_dist = defaultdict(int)
    for district in located_estates.values():
        got_by_dist[district] += 1
    coverage = {d: [got_by_dist[d], total_by_dist.get(d, 0)] for d in sorted(total_by_dist)}
    if previous:
        out_towns.update((t, data) for t, data in previous["towns"].items() if town_dist.get(t) != args.district)
        out_towns = OrderedDict(sorted(out_towns.items(), key=lambda kv: (town_dist.get(kv[0], ""), kv[0])))
        coverage.update((d, counts) for d, counts in previous["meta"]["coverage"].items() if d != args.district)
    schools_by_stage = {
        stage: [s for town in out_towns.values() for s in town.get(stage, {}).get("schools", [])]
        for stage in STAGES
    }
    n_area = sum(len(s["areas"]) for schools in schools_by_stage.values() for s in schools)
    dists = {town_dist[t] for t in out_towns}
    meta = {
        "title": f"上海市 {'/'.join(map(str, years))} 年公办小学、初中招生地段（按小区）",
        "year": years[-1] if years else None,
        "stages": list(STAGES),
        "districts": len(dists),
        "source": f"上海市各区教育局 {'/'.join(map(str, years))} 年义务教育阶段公办学校招生地段公示",
        "towns": len(out_towns),
        "primary_schools": len({s["name"] for s in schools_by_stage["primary"]}),
        "junior_schools": len({s["name"] for s in schools_by_stage["junior"]}),
        "coverage": coverage,
        "estates": sum(covered for covered, _ in coverage.values()),
        "areas": n_area,
        "built": date.today().isoformat(),
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "towns": out_towns}, f, ensure_ascii=False, separators=(",", ":"))

    total = len(estate_town)
    print(f"小区 {total} 个：街镇名直接匹配 {how['street']}，坐标落点 {how['coord']}，"
          f"公示街镇补定位 {how['miss'] - (total - len(located_estates))}，"
          f"落不进街镇 {total - len(located_estates)}（未进地图）")
    print(f"→ {meta['districts']} 个区 / {meta['towns']} 个街镇；小学 {meta['primary_schools']} 所、"
          f"初中 {meta['junior_schools']} 所；"
          f"{n_area} 条学校×小区")
    print("各区收录小区：" + "，".join(f"{d} {a}/{b}" for d, (a, b) in coverage.items()))
    print(f"已生成：{OUT}（{os.path.getsize(OUT) / 1024:.0f} KB）")


if __name__ == "__main__":
    main()
