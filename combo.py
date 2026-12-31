"""Bounded target search. Only Player.total determines whether a path is valid."""

from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from statistics import fmean
import json
import threading
import os
import time
import re

import distribution as stats
import mai_calculator as calc
import maimai_db

ERA = {"new": "신곡", "old": "구곡"}
RANKS = {name: a for a, (name, _) in calc.BORDERS.items() if name != "D"}
AP = 1010000
BEAM = 80
MAX_PATHS = 2400
MAX_STEPS = 12


def pct(score):
    return f"{score / 10000:.4f}%"


def parse_score(text):
    token = text.strip().upper()
    if token in RANKS:
        return RANKS[token]
    if token == "AP":
        return AP
    if not re.fullmatch(r"\d{1,3}(?:\.\d{1,4})?%?", token):
        raise ValueError("목표 랭크 또는 달성률을 확인하세요.")
    value = round(float(token.rstrip("%")) * 10000)
    if not 0 < value <= 1010000:
        raise ValueError("달성률 범위를 확인하세요.")
    return value


@dataclass(frozen=True)
class Goal:
    era: str
    level: int
    score: int
    key: int | None = None
    count: int = 1
    fixed: bool = True

    def label(self, p):
        title = (
            ERA[self.era]
            if self.key is None
            else f"{p.charts[self.key].title[:30]} · {p.charts[self.key].label}"
        )
        return f"{title} {self.level / 10:.1f} · {('AP' if self.score == AP else pct(self.score))}" + (
            f" × {self.count}" if self.count > 1 else ""
        )


def song_choices(index, p, query, difficulty=None):
    if not query.strip():
        raise ValueError("곡 제목을 입력하세요.")
    found = {}
    for option in index.autocomplete(query):
        song, kind = index.selections[option["value"]]
        for sheet in song["sheets"]:
            k = sheet.get("chartId")
            if sheet["type"] != kind or k not in p.charts or not index.available(sheet):
                continue
            if difficulty and sheet["difficulty"].lower() != difficulty.lower().replace(":", ""):
                continue
            found[k] = p.charts[k]
    return list(found.values())


def parse_line(index, p, line):
    fields = [v.strip() for v in line.rsplit("/", 3)]
    if len(fields) == 4 and fields[0] not in ERA.values():
        fields = [v.strip() for v in line.rsplit("/", 2)]
    if len(fields) not in (3, 4):
        raise ValueError("곡 / 난이도 / 목표 또는 신구곡 / 상수 / 목표 / 개수")
    title, diff, score = fields[:3]
    score = parse_score(score)
    if title in ERA.values():
        n = fields[3].removesuffix("개").strip() if len(fields) == 4 else "1"
        if (
            not re.fullmatch(r"\d{1,2}(?:\.\d)?", diff)
            or not 1 <= float(diff) <= 15
            or not n.isdecimal()
            or not 1 <= int(n) <= 50
        ):
            raise ValueError("상수 또는 개수를 확인하세요.")
        return [Goal("new" if title == "신곡" else "old", round(float(diff) * 10), score, count=int(n))]
    if len(fields) != 3 or not diff:
        raise ValueError("지정곡은 한 번만 등록하세요.")
    charts = song_choices(index, p, title, diff)
    from song_lookup import normalize, split_chart_name

    term = normalize(split_chart_name(title)[1])
    exact = {id(index.selections[e["value"]][0]) for e in index.entries if term in e["terms"]}
    ids = {s.get("chartId") for song in index.songs if id(song) in exact for s in song["sheets"]}
    matches = [c for c in charts if c.id in ids]
    if not matches:
        raise ValueError("곡명과 난이도를 확인하세요.")
    return [Goal(c.era, c.level, score, c.id) for c in matches]


def cached_stats(current):
    """Only use cached, unsuppressed statistics in a band containing the player."""
    result = {}
    ttl = int(os.getenv("MAISHIFT_STATS_TTL", 21600))
    with maimai_db.connect() as db:
        rows = db.execute(
            """SELECT data FROM cache WHERE key LIKE 'stats/level-charts?%' AND stamp>?
               AND json_extract(data,'$.band.from')<=? AND json_extract(data,'$.band.to')>?
               ORDER BY stamp""",
            (time.time() - ttl, current, current),
        )
        for (data,) in rows:
            for row in json.loads(data).get("charts", []):
                if not row.get("suppressed", True):
                    result[row["chartId"]] = row
    return result


class Skill:
    def __init__(self, p, stats_cache):
        self.player = p
        self.stats = stats_cache
        self.mean = {}
        self.floor = {}
        self.scores = defaultdict(list)
        self.ap_levels = []
        for k, r in p.records.items():
            level = p.charts[k].level
            self.scores[level].append(r["achievement"])
            if r["combo"] in calc.AP:
                self.ap_levels.append(level)
        for e, ids in p.best.items():
            self.mean[e] = fmean(p.charts[k].level for k in ids) if ids else p.current / 50 / 2.25
            self.floor[e] = min((p.base[k] for k in ids), default=0)
        for scores in self.scores.values():
            scores.sort()

    def cost(self, m):
        # Ranking units, not probabilities. One exceptionally difficult play dominates.
        c = m.chart
        scores = self.scores[c.level]
        old = self.player.records.get(c.id, {}).get("achievement", 0)
        typical = scores[int((len(scores) - 1) * 0.8)] if scores else calc.CAP
        experience = max(0, m.score - typical) / 10000
        proven = bool(scores and scores[-1] >= m.score)
        lift = max(0, c.level - self.mean[c.era]) / 4
        stretch = max(0, m.value - max(self.floor[c.era], self.player.current / 50)) / 12
        risk = (lift**2 + stretch**2) * (0.12 if proven else 1)
        if scores:
            risk += min(8, experience) * 0.6
        if old:
            risk = min(risk, 0.3 + max(0, m.score - old) / 3500)
        if m.score in calc.REVERSE:
            risk += 2
        if m.ap:
            risk += 1.8 + max(0, c.level - max(self.ap_levels, default=self.mean[c.era])) * 0.4
        rank = calc.rank(m.score)
        if rank in stats.SCORES:
            counts = stats.counts(self.stats.get(c.id), rank)
            if counts:
                risk += counts[1] / sum(counts)
        return 0.75 + risk


def signature(m, named):
    c = m.chart
    return (c.era, c.level, c.id if c.id in named else -1, m.score, m.ap)


def gains(p, path):
    last = p.current
    for j, m in enumerate(path, 1):
        total = p.total(path[:j])
        yield m, total - last
        last = total


@lru_cache(300)
def ordinary(level, ceiling):
    return tuple(
        (score, value)
        for score, value in calc.steps(level)
        if score <= ceiling and not score == ceiling == 1000000
    )


class Plan:
    def __init__(self, p, target, ap=0, goals=(), stats_cache=None):
        self.p = p
        self.target = target
        self.ap = ap
        self.goals = goals
        self.skill = Skill(p, stats_cache or {})
        self.named = set(p.best["old"]) | set(p.best["new"])
        self.fixed = []
        self.optional = set()
        self.paths = {}
        self.partial = False
        self.visited = 0
        self.final = None
        self.upgrades = []
        self.prepare()
        self.after = p.total(self.fixed)

    def prepare(self):
        p = self.p
        if self.ap not in (0, 1, 2) or self.ap and p.version < 25:
            raise ValueError("AP 개수를 확인하세요.")
        reserved = {g.key for g in self.goals if g.key is not None}
        used = set()
        for g in self.goals:
            if g.score == AP and not self.ap:
                raise ValueError("AP 허용 개수를 먼저 늘려 주세요.")
            if not 1 <= g.count <= 50 or g.key is not None and g.count != 1:
                raise ValueError("목표 개수를 확인하세요.")
            if g.key is not None:
                if g.key not in p.charts or g.key in used:
                    raise ValueError("중복되거나 변경된 채보입니다.")
                choices = [p.charts[g.key]]
                self.named.add(g.key)
            else:
                taken = reserved | self.named | used
                choices = [
                    c for k, c in p.charts.items() if k not in taken and (c.era, c.level) == (g.era, g.level)
                ]
                choices.sort(key=lambda c: -p.base.get(c.id, 0))
            remaining = g.count
            for c in choices:
                if (c.era, c.level) != (g.era, g.level):
                    raise ValueError("채보 버전이 변경되었습니다. 다시 조회하세요.")
                ap = g.score == AP
                score = c.ceiling if ap else g.score
                if c.ceiling == 1000000 and not ap and score >= c.ceiling:
                    continue
                if ap and p.version < 25:
                    continue
                m = calc.Move(c, score, calc.rating(c.level, score, ap, p.version), ap)
                if m.value <= p.base.get(c.id, 0) and (
                    not ap and score <= p.records.get(c.id, {}).get("achievement", 0) or ap
                ):
                    continue
                if g.fixed:
                    self.fixed.append(m)
                else:
                    self.optional.add(m)
                used.add(c.id)
                remaining -= 1
                if not remaining:
                    break
            if remaining:
                raise ValueError("이미 달성했거나 가능한 채보 수가 부족합니다. " + g.label(p))
        if sum(m.ap for m in self.fixed) > self.ap:
            raise ValueError("AP 허용 개수를 먼저 늘려 주세요.")
        self.fixed = tuple(self.fixed)

    def slots(self):
        p = self.p
        groups = defaultdict(list)
        used = {m.chart.id for m in self.fixed}
        individual = self.named | {m.chart.id for m in self.optional}
        cut = {e: p.cutoff(e, self.fixed) for e in ERA}
        for k, c in p.charts.items():
            floor = max(cut[c.era], p.base.get(k, 0))
            if k in used or calc.rating(c.level, c.ceiling, bool(self.ap), p.version) <= floor:
                continue
            key = (
                c.era,
                c.level,
                c.ceiling,
                k if k in individual else -1,
            )
            groups[key].append(c)
            if k in p.records:
                nxt = next(((a, v) for a, v in ordinary(c.level, c.ceiling) if v > floor), None)
                if nxt:
                    self.upgrades.append(calc.Move(c, *nxt))
                elif self.ap > sum(m.ap for m in self.fixed):
                    self.upgrades.append(calc.Move(c, c.ceiling, calc.rating(c.level, c.ceiling, True), True))
        self.upgrades.sort(key=self.skill.cost)
        slots = []
        for charts in groups.values():
            charts.sort(key=lambda c: -p.base.get(c.id, 0))
            c = charts[0]
            floor = max(cut[c.era], p.base.get(c.id, 0))
            options = [(a, v, False) for a, v in ordinary(c.level, c.ceiling) if v > floor]
            if self.ap and p.records.get(c.id, {}).get("combo") not in calc.AP:
                value = calc.rating(c.level, c.ceiling, True, p.version)
                if value > floor:
                    options.append((c.ceiling, value, True))
            for m in self.optional:
                if m.chart.id == c.id and m.value > floor and (not m.ap or self.ap):
                    options = [x for x in options if x[1] != m.value or x[2] != m.ap]
                    options.append((m.score, m.value, m.ap))
            if options:
                slots.append((charts, sorted(options, key=lambda x: x[1])))

        def order(slot):
            charts, options = slot
            return min(self.cost(calc.Move(charts[0], *o)) for o in [options[0], options[-1]])

        return sorted(slots, key=order)

    def cost(self, m):
        return 0.1 if m in self.optional else self.skill.cost(m)

    def accept(self, path, total):
        if self.final is not None and total > self.final:
            return
        if self.p.total(self.fixed + path) != total or any(
            self.p.total(self.fixed + path[:j] + path[j + 1 :]) >= total for j in range(len(path))
        ):
            return
        if self.final is None or total < self.final:
            self.final = total
            self.paths.clear()
        key = tuple(sorted(signature(m, self.named) for m in path))
        costs = [self.cost(m) for m in path]
        weight = sum(costs) + max(costs, default=0) * 1.6
        if key not in self.paths or weight < self.paths[key][0]:
            self.paths[key] = (weight, path)

    def run(self, seconds=3, budget=MAX_PATHS):
        self.explore(seconds, budget)
        # Preserve the old depth-first search as a short independent check on large
        # unedited targets. No virtual AP credit is passed to the legacy engine.
        if (
            self.partial
            and seconds >= 1
            and budget == MAX_PATHS
            and not self.goals
            and (self.final != self.target or min(map(len, self.paths), default=0) > 2)
        ):
            check = calc.Search(self.p, self.target).run(threading.Event(), seconds=0.25, budget=100)
            for path in check.results:
                total = self.p.total(path)
                if self.final is not None and total > self.final:
                    continue
                if len(self.paths) < budget or total < self.final or len(path) < min(map(len, self.paths)):
                    if len(self.paths) >= budget:
                        self.paths.popitem()
                    self.accept(path, total)
        return self

    def explore(self, seconds, budget):
        from bisect import bisect_left

        start = time.monotonic()
        slots = self.slots()
        if self.after >= self.target:
            self.accept((), self.after)
            return self
        # A relaxed upper bound even when every available slot could earn AP.
        fixed = {m.chart.id: m.value for m in self.fixed}
        peaks = {e: [] for e in ERA}
        for c in self.p.charts.values():
            value = fixed.get(c.id, calc.rating(c.level, c.ceiling, bool(self.ap), self.p.version))
            peaks[c.era].append(max(value, self.p.base.get(c.id, 0)))
        if sum(sum(sorted(v, reverse=True)[: calc.LIMITS[e]]) for e, v in peaks.items()) < self.target:
            return self
        # ponytail: exact breadth-first layers while small, then bounded diverse frontiers.
        frontier = [((), 0, 0, 0, 0.0)]
        p = self.p
        for depth in range(1, MAX_STEPS + 1):
            pending = []
            for path, first, pos, lower, weight in frontier:
                moves = self.fixed + path
                remaining = self.target - p.total(moves)
                cut = {e: p.cutoff(e, moves) for e in ERA}
                allow = sum(m.ap for m in moves) < self.ap
                for j in range(first, len(slots)):
                    if time.monotonic() - start >= seconds:
                        self.partial = True
                        return self
                    charts, options = slots[j]
                    offset = pos if j == first else 0
                    c = charts[offset]
                    floor = max(cut[c.era], p.base.get(c.id, 0))
                    lo = max(lower if j == first else 0, bisect_left(options, floor + 1, key=lambda x: x[1]))
                    hi = bisect_left(options, floor + remaining, key=lambda x: x[1])
                    for ix in range(lo, min(len(options), max(lo, hi) + 1)):
                        a, v, ap = options[ix]
                        if ap and not allow:
                            continue
                        m = calc.Move(c, a, v, ap)
                        gain = v - floor
                        self.visited += 1
                        if gain >= remaining:
                            self.accept(path + (m,), self.target + gain - remaining)
                            if len(self.paths) >= budget:
                                self.partial = True
                                return self
                            continue
                        again = offset + 1 < len(charts)
                        if not again and j + 1 == len(slots):
                            continue
                        if depth >= MAX_STEPS:
                            self.partial = True
                            continue
                        if len(pending) >= 4000:
                            self.partial = True
                            continue
                        state = (
                            path + (m,),
                            j if again else j + 1,
                            offset + 1 if again else 0,
                            ix if again else 0,
                            weight + self.cost(m),
                        )
                        pending.append((remaining - gain, state))
            if not pending:
                break
            if len(pending) <= BEAM:
                frontier = [x[1] for x in pending]
            else:
                self.partial = True
                # Retain both cheap stepping stones and progress toward the shortest solution.
                best = {}
                for left, state in pending:
                    k = (left, state[0][-1].chart.era)
                    if k not in best or state[-1] < best[k][-1]:
                        best[k] = state
                frontier = sorted(
                    best.values(), key=lambda s: s[-1] / max(1, p.total(self.fixed + s[0]) - self.after)
                )[:BEAM]
                if self.final == self.target and depth >= 6:
                    break
        return self

    def ranked(self):
        return [self.fixed + path for _, path in sorted(self.paths.values(), key=lambda x: x[0])]

    def select(self, n=5, shortest=True):
        paths = self.ranked()
        if not paths:
            return [], None
        short = min(paths, key=len) if shortest and self.final == self.target else None
        chosen = []
        seen = set()
        for path in paths:
            if path == short or shortest and any(self.cost(m) > 10 for m in path[len(self.fixed) :]):
                continue
            tail = path[len(self.fixed) :]
            kind = frozenset((m.chart.era, m.chart.id in self.named) for m in tail)
            if kind not in seen:
                seen.add(kind)
                chosen.append(path)
            if len(chosen) == n:
                break
        for path in paths:
            if len(chosen) == n:
                break
            if (
                path != short
                and path not in chosen
                and (not shortest or all(self.cost(m) <= 10 for m in path[len(self.fixed) :]))
            ):
                chosen.append(path)
        if not chosen and short is None:
            chosen = paths[:1]
        return chosen + ([short] if short is not None else []), short
