import itertools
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
                + [(c.id, calc.rating(c.level, calc.CAP, True), True)]
            )

        combos = {}
        for moves in itertools.product(*(choices(c) for c in charts)):
            path = tuple(m for m in moves if m)
            if sum(m[2] for m in path) <= 2:
                combos.setdefault(sum(m[1] for m in path), set()).add(path)
        for target in (1, 2, 7, 17, 24, 39, 57, 69, 72, 73, 75, 76, 1000):
            s = calc.Search(p, target).run(threading.Event())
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
        s = calc.Search(p, p.current + 15).run(threading.Event())
        self.assertTrue(s.results[0][0].ap)
        self.assertTrue(all(m.chart.id >= 100 or m.chart.id == 1 for path in s.results for m in path))
        keys = [(len(path), sum(m.ap for m in path)) for path in s.results]
        self.assertEqual(sorted(keys), keys)
        self.assertLessEqual(max(a for _, a in keys), 2)
        self.assertIn("일부", calc.Search(p, p.current + 15).run(threading.Event(), budget=5).status)
        event = threading.Event()
        event.set()
        self.assertIn("취소", calc.Search(p, p.current + 15).run(event).status)

    def test_no_break_or_pre_circle(self):
        c = calc.Chart(1, "new", 148, "A", "DX", 1000000)
        self.assertFalse(calc.Search(empty([c]), 321).run(threading.Event()).results)
        self.assertFalse(calc.Search(empty([c], 24), 320).run(threading.Event()).results)
        s = calc.Search(empty([c]), 320).run(threading.Event())
        self.assertEqual((s.results[0][0].score, s.results[0][0].ap), (1000000, True))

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
