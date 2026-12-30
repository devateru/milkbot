import asyncio
import itertools
import re
from unittest.mock import AsyncMock, Mock, patch
import threading
import unittest
from copy import deepcopy

import mai_calculator as calc
import rating_ui as ui
from preview_maimai import example_player


def empty(charts, version=26):
    return calc.Player(
        dict(rating=0, version=version, records=[], best=dict(new=[], old=[])),
        {c.id: c for c in charts},
        version,
    )


class Rating(unittest.TestCase):
    def test_all_ranks_descend_across_pages(self):
        for level in (10, 139, 148, 150):
            lines = [
                line
                for page in ui.rating_pages(level)
                for f in page.fields
                for line in f.value.splitlines()
            ]
            self.assertIn("(AP +1)", lines[0])
            scores = [float(line.split("%")[0]) for line in lines]
            self.assertEqual(scores, sorted(scores, reverse=True))
            self.assertEqual((scores[0], scores[-1]), (100.5, 0))

    def test_d_descends_across_pages_after_c(self):
        for level in (10, 139, 148, 150):
            fields = [f for page in ui.rating_pages(level) for f in page.fields]
            start = next(i for i, f in enumerate(fields) if f.name.startswith("D ·"))
            self.assertTrue(fields[start - 1].name.startswith("C ·"))
            lines = [line for f in fields[start:] for line in f.value.splitlines()]
            expected = [f"{ui.pct(a)} → {v}" for a, v in reversed(calc.steps(level)) if a < 500000]
            self.assertEqual(lines, expected)
            self.assertEqual(lines[-1], "0.0000% → 0")

    def test_borders(self):
        self.assertEqual(
            [calc.rating(148, s) for s in (970000, 980000, 990000, 995000, 1000000, 1005000)],
            [287, 294, 304, 310, 319, 333],
        )
        self.assertEqual(calc.rating(148, 1010000), 333)
        self.assertEqual(calc.rating(148, 1010000, True), 334)
        self.assertEqual(calc.rating(148, 1010000, True, 24), 333)
        self.assertEqual(calc.rating(148, 1004999), 330)
        self.assertEqual(calc.rating(148, 1004998), 321)
        self.assertEqual(calc.minimum(148, 320), 1001002)
        self.assertEqual(calc.minimum(148, 322), 1004999)
        self.assertIsNone(calc.minimum(148, 334))
        self.assertEqual(calc.era(25, 26), "new")
        self.assertEqual(calc.era(25, 27), "old")
        self.assertEqual(calc.era(26, 27), "old")
        self.assertEqual(calc.era(27, 27), "new")

    def test_reverse_value_format(self):
        fields = ui.rating_pages(145)[0].fields
        self.assertEqual(fields[1].name, "SSS · Rating 313-314 (323)")
        self.assertIn("100.4999% → 323 (역보더)", fields[1].value)

    def test_constant_source_does_not_block_verified_rating(self):
        chart = dict(id=1, difficulty="MASTER", internalLevel=148, internalLevelSource="estimated")
        song = dict(type="DX", title="Test", version=26, charts=[chart])
        charts = calc.catalogue([], dict(region="intl", version=26, songs=[song]))
        record = dict(
            chartId=1, combo="PLAYED", internalLevel=148, achievement=1000000, rating=319, ratingAccurate=False
        )
        data = dict(version=26, rating=319, records=[record], best=dict(new=[1], old=[]))
        player = calc.Player(data, charts, 26)
        self.assertTrue(calc.Search(player, 320).run(threading.Event()).results)
        record["rating"] = 318
        with self.assertRaises(ValueError):
            calc.Player(data, charts, 26)

    def test_minimum_ticks(self):
        for level in range(10, 151):
            prev = -1
            for score, value in calc.steps(level):
                self.assertGreater(value, prev)
                self.assertEqual(calc.rating(level, score), value)
                if score:
                    self.assertLess(calc.rating(level, score - 1), value)
                prev = value
        for s, coef in [
            (799999, 128),
            (969999, 176),
            (989999, 206),
            (999999, 214),
            (1004999, 222),
            (994999, 208),
            (979999, 200),
        ]:
            self.assertEqual(calc.rating(145, s), 145 * s * coef // 100000000)

    def test_choices(self):
        self.assertEqual(ui.choose(None, "", "", 14.5)[2], 145)
        for v in (None, 14.11, 15.1, 0):
            with self.assertRaises(ValueError):
                ui.choose(None, "", "master", v)

    def test_best_reselection(self):
        p = example_player()
        chart = p.charts[100]
        self.assertEqual(p.gain(chart, 0), 0)
        self.assertEqual(p.gain(chart, 333), 14)
        self.assertEqual(p.gain(p.charts[0], 316), 0)
        # Several new entries replace different original cutoffs.
        moves = tuple(
            calc.Move(c, calc.CAP, calc.rating(c.level, calc.CAP))
            for c in [p.charts[101], p.charts[102], p.charts[104]]
        )
        self.assertLess(p.total(moves) - p.current, sum(p.gain(m.chart, m.value) for m in moves))
        p.records[101] = dict(
            chartId=101,
            achievement=990000,
            combo="PLAYED",
            internalLevel=142,
            ratingAccurate=True,
            rating=calc.rating(142, 990000),
        )
        data = dict(records=list(p.records.values()), best=p.best, version=26, rating=p.current)
        q = calc.Player(data, p.charts, 26)
        self.assertEqual(p.total(moves), q.total(moves))
        self.assertTrue(
            any(
                m.chart.id == 101
                for path in calc.Search(q, q.current + 4).run(threading.Event()).results
                for m in path
            )
        )
        with self.assertRaises(ValueError):
            p.total(moves + moves)
        for changes in (
            dict(version=25),
            dict(stale=True),
            dict(rating=9),
            dict(best=dict(new=[], old=[])),
        ):
            with self.assertRaises(ValueError):
                calc.Player(dict(data, **changes), p.charts, 26)
        wrong = deepcopy(data)
        wrong["records"][0]["rating"] -= 1
        with self.assertRaises(ValueError):
            calc.Player(wrong, p.charts, 26)

    def test_outside_best_records_merge_with_unplayed(self):
        charts = {k: calc.Chart(k, "old", 139, str(k), "DX") for k in range(35)}
        records = [
            dict(chartId=k, internalLevel=139, rating=312, achievement=calc.CAP, combo="PLAYED")
            for k in charts
        ]
        for k, title in enumerate(("7 Wonders", "Latent Kingdom", "Unplayed"), 35):
            charts[k] = calc.Chart(k, "old", 149, title, "DX")
            if k < 37:
                score = 957623 if k == 35 else 954343
                records.append(dict(chartId=k, internalLevel=149, rating=calc.rating(149, score),
                                    achievement=score, combo="PLAYED"))
        data = dict(version=26, rating=312*35, records=records, best=dict(old=list(range(35)), new=[]))
        p = calc.Player(data, charts, 26)
        search = calc.Search(p, p.current + 6).run(threading.Event())
        self.assertEqual(search.status, "탐색 완료")
        self.assertEqual([ui.combination(search, path) for path in search.results if len(path) == 1],
                         [["구곡 14.9 99.9999% (+6)"]])
        self.assertTrue(all(p.total(path) == search.target for path in search.results))
        self.assertNotIn("일부", ui.combo_pages(search)[0].description)

    def test_search_vs_exhaustive(self):
        charts = [
            calc.Chart(1, "new", 10, "A", "DX"),
            calc.Chart(2, "old", 11, "B", "ST"),
            calc.Chart(3, "new", 12, "C", "DX"),
        ]
        p = empty(charts)

        def choices(c):
            return (
                [None]
                + [(c.id, v, False) for _, v in calc.steps(c.level) if v]
            )

        for limit in (0, 1, 2):
            combos = {}
            for moves in itertools.product(*(choices(c) for c in charts)):
                path = tuple(m for m in moves if m)
                combos.setdefault(sum(m[1] for m in path), set()).add(path)
            for target in (1, 2, 7, 17, 24, 39, 57, 69, 72, 73, 75, 76, 1000):
                s = calc.Search(p, target + limit, ap_count=limit).run(threading.Event())
                key = min((k for k in combos if k >= target), default=None)
                found = {tuple(sorted((m.chart.id, m.value, m.ap) for m in path)) for path in s.results}
                self.assertEqual(found, combos.get(key, set()), target)
                self.assertEqual(len(s.results), len(found))
                self.assertTrue(all(p.total(path) == key for path in s.results))

    def test_group_cardinality_and_limits(self):
        charts = [calc.Chart(k, "old", 148, "Title", "ST") for k in range(2)]
        p = empty(charts)
        s = calc.Search(p, 666).run(threading.Event())
        self.assertEqual(len(s.results), 1)
        self.assertEqual(len(set(m.chart.id for m in s.results[0])), 2)
        self.assertIn("× 2", ui.combination(s, s.results[0])[0])
        self.assertFalse(calc.Search(p, 669).run(threading.Event()).results)
        s = calc.Search(empty(charts[:1]), 322).run(threading.Event())
        self.assertEqual(s.results[0][0].value, 330)
        self.assertIn("최소 초과", ui.combo_pages(s)[0].description)
        p = example_player()
        self.assertIn("이미", calc.Search(p, p.current).run(threading.Event()).status)
        for count in range(3):
            s = calc.Search(p, p.current + 6, count).run(threading.Event())
            normal = calc.Search(p, p.current + 6 - count).run(threading.Event())
            self.assertEqual(s.results, normal.results)
            self.assertTrue(s.results)
            self.assertTrue(all(p.total(path) + count == s.goal for path in s.results))
        self.assertIn("AP만으로", calc.Search(p, p.current+1, 1).run(threading.Event()).status)
        with self.assertRaises(ValueError):
            calc.Search(p, p.current+1, 2)
        self.assertIn("일부", calc.Search(p, p.current + 15).run(threading.Event(), budget=5).status)
        event = threading.Event()
        event.set()
        self.assertIn("취소", calc.Search(p, p.current + 15).run(event).status)

    def test_no_break_or_pre_circle(self):
        c = calc.Chart(1, "new", 148, "A", "DX", 1000000)
        self.assertFalse(calc.Search(empty([c]), 321).run(threading.Event()).results)
        self.assertFalse(calc.Search(empty([c], 24), 320).run(threading.Event()).results)
        with self.assertRaises(ValueError):
            calc.Search(empty([c], 24), 320, 1)
        self.assertFalse(calc.Search(empty([c]), 320, 1).run(threading.Event()).results)

    def test_discord_limits(self):
        p = example_player()
        for page in ui.rating_pages(150, player=p) + ui.combo_pages(
            calc.Search(p, p.current + 15).run(threading.Event())
        ):
            self.assertLess(len(page), 6000)
            self.assertTrue(all(len(field.value) <= 1024 for field in page.fields))

    def test_large_catalogue_budget(self):
        p = example_player()
        for k in range(200, 6344):
            p.charts[k] = calc.Chart(k, "new" if k % 5 == 0 else "old", 100 + k % 51, "fixture", "DX")
        s = calc.Search(p, p.current + 350).run(threading.Event(), seconds=0)
        self.assertIn("일부", s.status)
        self.assertFalse(calc.Search(p, p.current + 1200).run(threading.Event()).results)
        s = calc.Search(p, p.current + 10).run(threading.Event(), budget=200)
        self.assertIn("일부", s.status)
        self.assertTrue(s.results)
        self.assertTrue(all(p.total(path) == s.target for path in s.results))

    def test_displayed_gains(self):
        p = example_player()
        for limit in range(3):
            search = calc.Search(p, p.current + 15, limit).run(threading.Event())
            self.assertTrue(search.results)
            for path in search.results:
                lines = ui.combination(search, path)
                self.assertEqual(
                    sum(int(gain) * int(count or 1) for line in lines
                        for gain, count in re.findall(r"\+(\d+)(?: × (\d+))?", line.split("(")[-1])),
                    p.total(path) - p.current,
                )
                self.assertEqual(any(" AP" in line for line in lines), any(m.ap for m in path))
            for page in ui.combo_pages(search):
                self.assertNotIn("탐색 완료", page.description)
                self.assertTrue(all(" AP " not in f.name and "추가 AP" not in f.value for f in page.fields))
                self.assertEqual(page.footer.text.split(" · ")[-1], "maishift 데이터")
        for limit in (-1, 3):
            with self.assertRaises(ValueError):
                calc.Search(p, p.current + 1, limit)
        incomplete = calc.Search(p, p.current + 15).run(threading.Event(), budget=1)
        self.assertIn("일부", ui.combo_pages(incomplete)[0].description)

    def test_goal_ranges_and_graduation_first(self):
        a = calc.Chart(1, "old", 149, "A", "DX")
        b = calc.Chart(2, "old", 149, "B", "DX")
        low = calc.Move(a, 998760, 314)
        self.assertEqual(ui.score_goal(low), "99.8760~99.9998%")
        self.assertEqual(ui.score_goal(calc.Move(a, 999999, 318)), "99.9999%")
        top = calc.Move(a, calc.CAP, 335)
        self.assertEqual(ui.score_goal(top), "100.5000% ↑")
        search = calc.Search(empty([a,b]), 335)
        search.results = [(low,), (top, calc.Move(b,calc.CAP,335)), (top,)]
        page = ui.combo_pages(search)[0]
        self.assertEqual([f.name for f in page.fields], ["조합 1 · 1회", "조합 2 · 2회", "조합 3 · 1회"])
        self.assertIn("99.8760",page.fields[2].value)

    def test_grouped_gain_changes_cutoff(self):
        p = example_player()
        moves = [calc.Move(calc.Chart(k, "new", 145, "A", "DX"), calc.CAP, 326) for k in (500, 501)]
        # The second new score displaces 316 rather than 315.
        self.assertEqual(p.total(moves) - p.current, 21)
        search = calc.Search(p, p.current + 21)
        self.assertTrue(ui.combination(search, moves)[0].endswith("× 2 (+11, +10)"))
        upgrade = calc.Move(p.charts[1], calc.CAP, 316, True)
        lines = ui.combination(search, moves + [upgrade])
        self.assertIn("→ AP (+1)", lines[0])
        self.assertTrue(lines[1].endswith("× 2 (+10 × 2)"))

    def test_no_repeated_descriptions(self):
        pages = ui.rating_pages(145, player=example_player())
        text = str([page.to_dict() for page in pages])
        for phrase in ("가상 신규", "최소 달성률", "공개 계수", "SEGA"):
            self.assertNotIn(phrase, text)
        self.assertIn("maishift 데이터", text)
        self.assertIn("역보더", text)


class APButtons(unittest.IsolatedAsyncioTestCase):
    async def test_change_without_refetch(self):
        p = example_player()
        target = p.current + 15
        i = Mock(response=AsyncMock(), edit_original_response=AsyncMock(), followup=AsyncMock())
        with patch("maishift.player") as get:
            await ui.show_combos(i, p, target, 0, asyncio.Lock())
            for limit, delta in [(0, 1), (1, 1), (2, -1), (1, -1), (0, 0)]:
                view = i.edit_original_response.call_args.kwargs["view"]
                self.assertIs(view.player, p)
                self.assertEqual(view.target, target)
                self.assertEqual(view.page, 0)
                self.assertEqual(view.count.label, f"AP 개수: {limit}개")
                self.assertTrue(view.count.disabled)
                self.assertEqual((view.minus.disabled, view.plus.disabled), (limit == 0, limit == 2))
                self.assertFalse(any("AP" in f.value for page in view.pages for f in page.fields))
                self.assertNotIn("AP 조합", str(view.to_components()))
                if limit:
                    self.assertIn(f"AP +{limit} · 남은 필요량 +{15-limit}", view.pages[0].description)
                await view.next.callback(i)
                self.assertEqual(view.page, 1)
                if delta:
                    await (view.plus if delta > 0 else view.minus).callback(i)
                    self.assertIn(f"AP {limit + delta}개", i.response.edit_message.call_args.kwargs["content"])
                    i.followup.send.assert_not_called()
            get.assert_not_called()
