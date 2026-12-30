"""maishift level-charts. Ratings are half-open, constants are integer tenths."""

import os
import re
from fractions import Fraction
from urllib.parse import urlencode
from dataclasses import dataclass

import maishift
from interactions import Problem
from mai_calculator import CAP, rating as chart_rating
from statistics import fmean

SCORES = {
    "AAA": 940000,
    "S": 970000,
    "S+": 980000,
    "SS": 990000,
    "SS+": 995000,
    "SSS": 1000000,
    "SSS+": 1005000,
}
LOWER = ["LT_94", "AAA", "S", "S_PLUS", "SS", "SS_PLUS", "SSS"]
COMBOS = {"FC": "FULL_COMBO", "FC+": "FULL_COMBO_PLUS", "AP": "ALL_PERFECT", "AP+": "ALL_PERFECT_PLUS"}
SORTS = [*reversed(SCORES), *reversed(COMBOS)]
ERAS = {"all": "전체", "new": "신곡", "old": "구곡"}
APPROX = "마이시프트 데이터 기반으로 근사한 수치입니다."
SINGLE = "조회 범위가 좁아 기존 레이팅 구간의 통계를 그대로 표시했습니다."
MANUAL = "기본 프리셋을 사용하려면 마이시프트 계정 연동이 필요합니다. 조회 옵션을 직접 입력하거나 /마이시프트 연동을 실행해 주세요."


def automatic(data, era):
    if not data:
        raise ValueError(MANUAL)
    n = 15 if era == "new" else 35
    ids = data["best"][era]
    records = {r["chartId"]: r for r in data["records"]}
    if len(set(ids)) != n or any(not isinstance(records.get(i, {}).get("rating"), int) for i in ids):
        raise ValueError(f"B{n} 기록이 부족합니다. 상수를 직접 입력하세요.")
    rating = min(records[i]["rating"] for i in ids)
    for level in range(10, 151):
        # Matching the current cutoff does not increase the player's total.
        if chart_rating(level, CAP) > rating:
            return level, level + 6
    raise ValueError("해당 레이팅에 대응하는 상수가 없습니다. 직접 입력하세요.")


def filters(data, levels="", low="", high="", sort="SSS+", era="all"):
    ranges = {}
    if levels.strip():
        m = re.fullmatch(r"\s*(\d{1,2}(?:\.\d)?)\s*[~-]\s*(\d{1,2}(?:\.\d)?)\s*", levels)
        if not m:
            raise ValueError("상수를 13.9~14.2처럼 0.1 단위로 입력하세요.")
        a, b = [round(float(i) * 10) for i in m.groups()]
        if not 10 <= a <= b <= 150:
            raise ValueError("상수 범위는 1.0~15.0입니다.")
    for e in ("new", "old") if era == "all" else (era,):
        ranges[e] = (a, b) if levels.strip() else automatic(data, e)
    if not low or not high:
        if not data or data.get("rating") is None:
            raise ValueError(MANUAL)
        low = low or str(data["rating"])
        high = high or str(data["rating"] + 250)
    if not (low.isdecimal() and high.isdecimal() and 13000 <= int(low) < int(high) <= 17000):
        raise ValueError("레이팅은 13000~17000 사이에서 최소보다 최대가 크게 입력하세요.")
    return ranges, int(low), int(high), sort


def bands(low, high):
    if not 13000 <= low < high <= 17000:
        raise ValueError("통계 범위를 벗어났습니다.")
    coarse = [13000, 13500, *range(14000, 17001, 250)]
    fine = list(range(16000, 17001, 50))
    for edges in (fine, coarse):
        for a, b in zip(edges, edges[1:]):
            if a <= low < high <= b:
                return [(a, b)], SINGLE if (a, b) != (low, high) else ""
    edges = coarse[:]
    for a, b in zip(coarse, coarse[1:]):
        if a >= 16000 and (a < low < b or a < high < b):
            edges.extend(range(a + 50, b, 50))
    edges.sort()
    return [(a, b) for a, b in zip(edges, edges[1:]) if a < high and b > low], (
        "" if low in edges and high in edges else APPROX
    )


def counts(row, sort):
    if not row or row.get("suppressed", True) or not row.get("counts") or not row.get("players"):
        return None
    c = row["counts"]
    n = row["players"]
    # AP 100.5+ is absent from score buckets. Subtract only strictly lower scores.
    keys = (
        LOWER[: list(SCORES).index(sort) + 1]
        if sort in SCORES
        else list(COMBOS.values())[list(COMBOS).index(sort) :]
    )
    if n < 5 or any(type(c.get(k)) is not int or c[k] < 0 for k in keys):
        return None
    total = sum(c[k] for k in keys)
    hit = n - total if sort in SCORES else total
    return (hit, n - hit) if 0 <= hit <= n else None


def estimate(parts, values, low, high):
    if not parts or len(parts) != len(values) or any(v is None for v in values):
        return None
    totals = [Fraction(), Fraction()]
    for i, (a, b) in enumerate(parts):
        for j, value in enumerate(values[i]):
            if len(parts) == 1 or low <= a and b <= high:
                totals[j] += value
                continue
            # Linear density for successes and failures separately, preserving each bucket's mass.
            k = 1 if i == 0 else i - 1
            c, d = parts[k]
            mid = Fraction(a + b, 2)
            density = Fraction(value, b - a)
            slope = (Fraction(values[k][j], d - c) - density) / (Fraction(c + d, 2) - mid)
            limit = 2 * density / (b - a)
            slope = max(-limit, min(limit, slope))
            x, y = max(a, low) - mid, min(b, high) - mid
            totals[j] += (y - x) * (density + slope * (x + y) / 2)
    if sum(totals):
        return (
            float(max(0, min(100, 100 * totals[0] / sum(totals)))),
            sum(sum(pair) for pair in values),
            float(sum(totals)),
        )


def percent(parts, values, low, high):
    result = estimate(parts, values, low, high)
    return result[0] if result else None


def achieved(record, sort):
    if not record:
        return False
    if sort in SCORES:
        return record["achievement"] >= SCORES[sort]
    combos = ["PLAYED", *COMBOS.values()]
    return combos.index(record["combo"]) >= combos.index(COMBOS[sort])


@dataclass(frozen=True)
class Result:
    header: str
    note: str
    rows: list
    handle: str = ""
    source: str = "maishift 데이터"

    @property
    def average(self):
        values = [row[2] for row in self.rows if row[2] is not None]
        return fmean(values) if values else None


def query(songs, data, options, *, preset=False, include_updated=False):
    ranges, low, high, sort = options
    parts, note = bands(low, high)
    if data and data.get("stale"):
        raise Problem("최신 개인 기록을 조회하지 못했습니다.")
    if preset and not data:
        raise ValueError(MANUAL)
    records = {r["chartId"]: r for r in data["records"]} if data else {}
    if preset:
        updated = set(data["best"]["new"]) | set(data["best"]["old"])
        if not updated.issubset(records):
            raise Problem("개인 기록과 베스트 목록이 일치하지 않습니다.")
    candidates = []
    for song in songs:
        for s in song["sheets"]:
            if s["type"] == "utage" or s["era"] not in ranges:
                continue
            a, b = ranges[s["era"]]
            if a <= round(s["internalLevelValue"] * 10) <= b:
                if preset:
                    cid = s.get("chartId")
                    if not cid or achieved(records.get(cid), "SSS+"):
                        continue
                    if not include_updated and cid in updated:
                        continue
                candidates.append((song, s))
    levels = {s["level"] for _, s in candidates if "chartId" in s}
    if not candidates:
        raise ValueError("조건에 맞는 채보가 없습니다.")
    if not levels:
        raise Problem(
            "해당 조건에 매핑된 채보가 없습니다. 마이시프트 API 키와 곡 갱신 상태를 확인하세요."
        )
    tables = []
    ttl = int(os.getenv("MAISHIFT_STATS_TTL", 21600))
    for a, b in parts:
        table = {}
        for level in sorted(levels):
            path = "stats/level-charts?" + urlencode(dict(level=level, rating=f"{a}-{b}"))
            payload = maishift.public(path, 15, ttl)
            if payload["band"] != {"from": a, "to": b}:
                raise Problem("응답 레이팅 구간이 일치하지 않습니다.")
            for row in payload["charts"]:
                table[row["chartId"]] = counts(row, sort)
        tables.append(table)
    results = []
    for song, s in candidates:
        cid = s.get("chartId")
        ratio, sample, population = estimate(parts, [t.get(cid) for t in tables], low, high) or (
            None,
            None,
            None,
        )
        results.append((song, s, ratio, achieved(records.get(cid), sort), sample, population))
    results.sort(key=lambda x: (-(x[2] if x[2] is not None else -1), x[0]["title"], x[1]["difficulty"]))

    def span(r):
        return f"{r[0] / 10:.1f}~{r[1] / 10:.1f}"

    label = (
        "상수 " + span(ranges["new"])
        if not preset and len(ranges) == 2 and ranges["new"] == ranges["old"]
        else " · ".join(ERAS[e] + " " + span(r) for e, r in ranges.items())
    )
    header = f"{label} │ 레이팅 {low}~{high} 미만 │ ≥ {sort}"
    if note == SINGLE:
        header += f"\n적용 레이팅 {parts[0][0]}~{parts[0][1]}"
    if preset:
        header += "\n달성 제외" + (" · 갱신 포함" if include_updated else "")
    else:
        header += "\n달성 포함"
    source = "maishift 데이터"
    if note == APPROX:
        partial = [
            f"{a}–{b} 구간 {100 * (min(b, high) - max(a, low)) / (b - a):g}% 반영"
            for a, b in parts
            if low > a or high < b
        ]
        source += " 기반 추정치 (" + ", ".join(partial) + ")"
    handle = data.get("handle") if data and data.get("records") else ""
    return Result(header, note, results, handle or "", source)


def chart_label(s):
    kind = "ST" if s["type"] == "std" else s["type"].upper()
    diff = "Re:MASTER" if s["difficulty"] == "remaster" else s["difficulty"].upper()
    return f"{kind} {diff} {s['internalLevelValue']:.1f}"


def ratio_label(ratio):
    return "자료 없음" if ratio is None else f"{ratio:.2f}%"
