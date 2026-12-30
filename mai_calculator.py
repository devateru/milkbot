"""maimai DX. Integer level ×10, achievement ×10000, coefficient ×10."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from functools import lru_cache
from time import monotonic
from interactions import Problem

CAP = 1005000
LIMITS = {"new": 15, "old": 35}
# Explicit point exceptions only. The 49.9999 and 59.9999 hypotheses are unverified.
REVERSE = {799999: 128, 969999: 176, 989999: 206, 999999: 214, 1004999: 222}
BORDERS = {
    0: ("D", 0),
    100000: ("D", 16),
    200000: ("D", 32),
    300000: ("D", 48),
    400000: ("D", 64),
    500000: ("C", 80),
    600000: ("B", 96),
    700000: ("BB", 112),
    750000: ("BBB", 120),
    800000: ("A", 136),
    900000: ("AA", 152),
    940000: ("AAA", 168),
    970000: ("S", 200),
    980000: ("S+", 203),
    990000: ("SS", 208),
    995000: ("SS+", 211),
    1000000: ("SSS", 216),
    CAP: ("SSS+", 224),
}
STARTS = tuple(BORDERS)
AP = {"ALL_PERFECT", "ALL_PERFECT_PLUS"}


def era(version, current):
    # DX base versions start at 13. A PLUS release retains its base game.
    return "new" if version >= 13 and (version - 13) // 2 == (current - 13) // 2 else "old"


def rank(score):
    return BORDERS[STARTS[bisect_right(STARTS, score) - 1]][0]


def rating(level, score, ap=False, version=26):
    if not 10 <= level <= 150 or not 0 <= score <= 1010000:
        raise ValueError("상수 또는 달성률 범위를 확인하세요.")
    score = min(score, CAP)
    coeff = REVERSE.get(score, BORDERS[STARTS[bisect_right(STARTS, score) - 1]][1])
    return level * score * coeff // 100_000_000 + int(ap and version >= 25)


@lru_cache(150)
def steps(level):
    """First display tick for each reachable rating, including reverse borders."""
    starts = sorted((*STARTS, *REVERSE))
    result = []
    for lo, hi in zip(starts, starts[1:] + [CAP + 1]):
        initial = rating(level, lo)
        for value in range(initial, rating(level, hi - 1) + 1):
            if result and result[-1][1] == value:
                continue
            mult = level * REVERSE.get(lo, BORDERS.get(lo, ("", 0))[1])
            score = lo if value == initial else (value * 100_000_000 + mult - 1) // mult
            result.append((score, value))
    return tuple(result)


def minimum(level, target):
    return next((score for score, value in steps(level) if value >= target), None)


@dataclass(frozen=True, slots=True)
class Chart:
    id: int
    era: str
    level: int
    title: str
    label: str
    ceiling: int = CAP


@dataclass(frozen=True, slots=True)
class Move:
    chart: Chart
    score: int
    value: int
    ap: bool = False


def catalogue(songs, remote):
    if not remote or remote.get("region") != "intl" or not remote.get("songs"):
        raise Problem("국제판 마이시프트 곡 목록을 먼저 갱신하세요.")
    notes = {
        s["chartId"]: s.get("noteCounts") or {}
        for song in songs
        for s in song["sheets"]
        if s.get("chartId")
    }
    charts = {}
    for song in remote["songs"]:
        group = era(song["version"], remote["version"])
        for s in song["charts"]:
            k = s["id"]
            label = (
                ("ST" if song["type"] == "STANDARD" else "DX")
                + " "
                + s["difficulty"].replace("RE_MASTER", "Re:MASTER")
            )
            ceiling = 1000000 if notes.get(k, {}).get("break") == 0 else CAP
            if k in charts or song["version"] > remote["version"]:
                raise Problem("국제판 곡 목록의 버전 또는 채보 ID를 확인하세요.")
            charts[k] = Chart(
                k,
                group,
                s["internalLevel"],
                song["title"],
                label,
                ceiling,
            )
    return charts


class Player:
    def __init__(self, data, charts, version):
        if data.get("stale"):
            raise Problem("최신 개인 기록을 조회하지 못했습니다. 잠시 후 다시 시도하세요.")
        if type(version) is not int or version <= 0:
            raise Problem("곡 DB의 국제판 버전 정보가 없습니다.")
        if type(data.get("version")) is not int or data["version"] != version:
            raise Problem("개인 기록과 곡 DB의 국제판 버전이 다릅니다. 잠시 후 다시 시도하세요.")
        if not isinstance(data.get("rating"), int):
            raise Problem("현재 레이팅 정보가 없습니다.")
        self.handle = data.get("handle") or ""
        self.current = data["rating"]
        self.charts = charts
        self.version = version
        self.records = {}
        self.base = {}
        self.best = data["best"]
        self.top = {}
        for r in data["records"]:
            k = r["chartId"]
            c = charts.get(k)
            if not c or c.level != r["internalLevel"] or k in self.records:
                raise Problem("곡 목록과 개인 기록의 채보 ID 또는 상수가 일치하지 않습니다.")
            ap = r["combo"] in AP
            if ap and r["achievement"] < c.ceiling:
                raise Problem("AP 기록과 달성률이 일치하지 않습니다.")
            v = rating(c.level, r["achievement"], ap, version)
            if v != r["rating"]:
                raise Problem("단곡 레이팅을 재현하지 못했습니다. 상수·버전·AP를 확인하세요.")
            self.records[k] = r
            self.base[k] = v
        for group, n in LIMITS.items():
            ids = self.best[group]
            rows = sorted(((v, k) for k, v in self.base.items() if charts[k].era == group), reverse=True)[
                :n
            ]
            if (
                len(set(ids)) != len(ids)
                or any(k not in self.records or charts[k].era != group for k in ids)
                or sorted((self.base[k] for k in ids), reverse=True) != [v for v, k in rows]
            ):
                raise Problem(f"B{n} 기록이 누락되었거나 상수·신구곡 분류가 일치하지 않습니다.")
            self.top[group] = sorted(((self.base[k], k) for k in ids), reverse=True)
        if self.total(()) != self.current:
            raise Problem(
                "현재 전체 레이팅이 계산 결과와 다릅니다. 마이시프트 기록을 다시 동기화하세요."
            )

    def cutoff(self, group, moves):
        changed = {m.chart.id: m.value for m in moves if m.chart.era == group}
        values = [v for v, k in self.top[group] if k not in changed] + list(changed.values())
        n = LIMITS[group]
        return sorted(values, reverse=True)[n - 1] if len(values) >= n else 0

    def total(self, moves):
        # Scores never decrease. Unchanged charts below the initial cutoff cannot enter.
        changes = {m.chart.id: m for m in moves}
        if len(changes) != len(moves):
            raise ValueError("한 채보를 두 번 선택할 수 없습니다.")
        total = 0
        for group, n in LIMITS.items():
            values = [v for v, k in self.top[group] if k not in changes]
            values.extend(max(m.value, self.base.get(m.chart.id, 0)) for m in moves if m.chart.era == group)
            total += sum(sorted(values, reverse=True)[:n])
        return total

    def gain(self, c, value):
        return self.total((Move(c, 0, value),)) - self.current


class Search:
    """Bounded exact enumeration by depth and AP count. IDs in a fresh group are interchangeable."""

    def __init__(self, player, target, max_ap=0):
        if max_ap not in (0, 1, 2):
            raise ValueError("신규 AP 허용 개수는 0~2개입니다.")
        self.max_ap = max_ap
        self.player = player
        self.target = target
        self.results = []
        self.visited = 0
        self.status = "탐색 중"

    def run(self, cancel, seconds=10, budget=45000):
        p = self.player
        if self.target <= p.current:
            self.status = "이미 달성한 목표입니다."
            return self
        deadline = monotonic() + seconds
        groups = {}
        upper = 0
        for e, n in LIMITS.items():
            cutoff = p.top[e][-1][0] if len(p.top[e]) == n else 0
            maxima = []
            for k, c in p.charts.items():
                if c.era != e:
                    continue
                old = p.records.get(k)
                ap = bool(old and old["combo"] in AP)
                peak = rating(c.level, c.ceiling, ap, p.version)
                maxima.append(peak)
                if peak + (self.max_ap > 0 and not ap and p.version >= 25) <= max(cutoff, p.base.get(k, 0)):
                    continue
                # Outside B35/B15 every qualifying move replaces the same cutoff.
                key = (e, c.level, c.ceiling, k if k in p.best[e] else None)
                groups.setdefault(key, []).append(c)
            upper += sum(sorted(maxima, reverse=True)[:n])
        if upper + self.max_ap < self.target:
            self.status = "현재 조건에서는 목표에 도달할 수 없습니다."
            return self
        slots = []
        peaks = {e: [] for e in LIMITS}
        for charts in groups.values():
            c = charts[0]
            old = p.records.get(c.id)
            floor = p.top[c.era][-1][0] if len(p.top[c.era]) == LIMITS[c.era] else 0
            floor = max(floor, p.base.get(c.id, 0))
            regular = [
                (a, v, False)
                for a, v in steps(c.level)
                if a <= c.ceiling and not (c.ceiling == a == 1000000) and v > floor
            ]
            bonus = []
            if self.max_ap and p.version >= 25 and (not old or old["combo"] not in AP):
                v = rating(c.level, c.ceiling, True, p.version)
                if v > floor:
                    bonus = [(c.ceiling, v, True)]
            if regular or bonus:
                choices = regular + bonus
                peaks[c.era].extend([rating(c.level, c.ceiling)] * min(len(charts), LIMITS[c.era]))
                slots.append((charts, choices, [x[1] for x in choices], len(regular)))
        slots.sort(key=lambda s: (-s[0][0].level, s[0][0].era, s[0][0].id))
        # Relax chart identity for the bound: the i-th largest new score can at
        # most replace the i-th lowest incumbent. Bonus points are bounded separately.
        gains = []
        for group, n in LIMITS.items():
            low = sorted([v for v, _ in p.top[group]] + [0] * (n - len(p.top[group])))
            gains.extend(max(0, peak - base) for peak, base in zip(sorted(peaks[group], reverse=True), low))
        upper_gain = [0]
        for gain in sorted(gains, reverse=True):
            upper_gain.append(upper_gain[-1] + gain)
        over = None
        memory = 0
        path = []

        def visit(start, left, aps, used=0, first=0):
            nonlocal over, memory
            if cancel.is_set() or monotonic() >= deadline or memory >= budget:
                raise InterruptedError
            current = p.total(path)
            if current + upper_gain[left] + aps < self.target:
                return
            cutoffs = {e: p.cutoff(e, path) for e in LIMITS}
            for j in range(start, len(slots)):
                charts, options, values, regular_count = slots[j]
                pos = used if j == start else 0
                c = charts[pos]
                # A previously unselected chart displaces the current cutoff or its own old value.
                floor = max(cutoffs[c.era], p.base.get(c.id, 0))
                required = max(1, self.target - current - upper_gain[left - 1] - aps)
                idx0 = max(first if j == start else 0, bisect_left(values, floor + required))
                if aps == left:
                    idx0 = max(idx0, regular_count)
                indices = range(idx0, len(options) if aps else regular_count)
                if self.results and over is None:
                    # Each remaining essential play contributes at least one point.
                    cap = floor + self.target - current - (left - 1)
                    indices = range(idx0, min(indices.stop, bisect_left(values, cap + 1)))
                for idx in indices if left == 1 else reversed(indices):
                    score, v, ap = options[idx]
                    self.visited += 1
                    if self.visited % 512 == 0 and (cancel.is_set() or monotonic() >= deadline):
                        raise InterruptedError
                    path.append(Move(c, score, v, ap))
                    value = current + v - floor
                    if value >= self.target:
                        if left == 1 and (
                            value == self.target or not self.results or over is not None and value <= over
                        ):
                            if p.total(path) == value and all(
                                p.total(path[:i] + path[i + 1 :]) < value for i in range(len(path))
                            ):
                                if (
                                    value == self.target
                                    and over is not None
                                    or value > self.target
                                    and (over is None or value < over)
                                ):
                                    self.results.clear()
                                    memory = 0
                                over = value if value > self.target else None
                                self.results.append(tuple(path))
                                memory += len(path)
                                if memory >= budget:
                                    raise InterruptedError
                        path.pop()
                        if left == 1:
                            break
                        continue
                    if left > 1:
                        if pos + 1 < len(charts):
                            visit(j, left - 1, aps - ap, pos + 1, idx)
                        else:
                            visit(j + 1, left - 1, aps - ap)
                    path.pop()

        try:
            for depth in range(
                1,
                min(len(gains), self.target - p.current) + 1,
            ):
                for aps in range(min(depth, self.max_ap) + 1):
                    visit(0, depth, aps)
            self.status = "탐색 완료"
        except InterruptedError:
            self.status = "사용자 취소 · 일부 결과" if cancel.is_set() else "시간·메모리 한도 · 일부 결과"
        return self
