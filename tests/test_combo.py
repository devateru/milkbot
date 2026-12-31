import asyncio
from dataclasses import replace
from io import BytesIO
from itertools import product
import unittest
from unittest.mock import Mock, AsyncMock, patch

from PIL import Image
import combo
import combo_tree
import combo_ui as ui
import mai_calculator as calc
from combo import Goal, Plan
from song_lookup import SongLookup
from preview_maimai import example_player


def make_player(charts, records=()):
    best = {e: [] for e in calc.LIMITS}
    by_id = {c.id: c for c in charts}
    rows = []
    total = 0
    for k, score, ap in records:
        c = by_id[k]
        rows.append(
            dict(
                chartId=k,
                internalLevel=c.level,
                achievement=score,
                rating=calc.rating(c.level, score, ap),
                combo="ALL_PERFECT" if ap else "PLAYED",
            )
        )
    for e, n in calc.LIMITS.items():
        top = sorted((r for r in rows if by_id[r["chartId"]].era == e), key=lambda r: -r["rating"])[:n]
        best[e] = [r["chartId"] for r in top]
        total += sum(r["rating"] for r in top)
    return calc.Player(dict(records=rows, rating=total, best=best, version=26, handle="tester"), by_id, 26)


def gold():
    charts = []
    rows = []
    for era, n in calc.LIMITS.items():
        for j in range(n):
            k = len(charts)
            charts.append(calc.Chart(k, era, 128 + j % 3, "Played", "DX MASTER"))
            rows.append((k, 1000000 if j % 3 == 2 else calc.CAP, False))
        for level in range(120, 151):
            for j in range(5):
                charts.append(calc.Chart(len(charts), era, level, "New", "DX MASTER"))
    return make_player(charts, rows)


def example(n=3):
    charts = [calc.Chart(i, "old", 140, "Song", "DX MASTER") for i in range(n)]
    return make_player(charts, [(i, 1000000, False) for i in range(n)])


def songs():
    return SongLookup(
        [
            dict(
                title="Title",
                aliases=["별명"],
                artist="Artist",
                songId="a",
                sheets=[
                    dict(
                        type=t,
                        chartId=k,
                        difficulty="master",
                        internalLevelValue=14.0,
                        regions=dict(intl=True),
                        ko="한국제목",
                    )
                    for t, k in [("dx", 0), ("std", 1)]
                ],
            )
        ],
        [],
    )


class Search(unittest.TestCase):
    def test_gold_and_verified_gains(self):
        p = gold()
        plan = Plan(p, p.current + 60).run()
        paths, short = plan.select()
        self.assertTrue(14000 <= p.current < 14500)
        self.assertEqual(plan.final, p.current + 60)
        self.assertGreater(len(paths), 1)
        self.assertLessEqual(len(paths), 6)
        self.assertEqual(len(short), min(map(len, plan.ranked())))
        self.assertTrue(all(m.chart.level != 150 or m.score < calc.CAP for path in paths[:-1] for m in path))
        self.assertTrue(any(len(path) > len(short) for path in paths))
        self.assertTrue(any(len({m.chart.era for m in path}) > 1 for path in paths))
        for path in plan.ranked():
            self.assertEqual(len(path), len({m.chart.id for m in path}))
            self.assertEqual(p.total(path), plan.final)
            self.assertEqual(sum(v for _, v in combo.gains(p, path)), 60)

    def test_experience_and_stats(self):
        p = gold()
        c = next(c for c in p.charts.values() if c.level == 150)
        m = calc.Move(c, calc.CAP, 337)
        raw = combo.Skill(p, {}).cost(m)
        skilled = combo.Skill(p, {})
        skilled.scores[150] = [calc.CAP]
        self.assertLess(skilled.cost(m), raw)
        row = dict(suppressed=False, players=12, counts=dict.fromkeys(combo.stats.LOWER, 1))
        self.assertGreater(combo.Skill(p, {c.id: row}).cost(m), raw)
        row["suppressed"] = True
        self.assertEqual(combo.Skill(p, {c.id: row}).cost(m), raw)

    def test_small_all_and_ap(self):
        charts = [calc.Chart(1, "old", 10, "A", "ST"), calc.Chart(2, "new", 11, "B", "DX")]
        p = make_player(charts)
        for ap in range(3):
            values = [
                [0] + [v for _, v in calc.steps(c.level) if v] + [calc.rating(c.level, calc.CAP, True)]
                for c in charts
            ]
            for target in (1, 9, 24, 43, 46, 47, 48, 49, 50):
                valid = [
                    v
                    for v in product(*values)
                    if sum(v) >= target and sum(k == vs[-1] for k, vs in zip(v, values)) <= ap
                ]
                result = Plan(p, target, ap).run()
                total = min(map(sum, valid), default=None)
                self.assertFalse(result.partial)
                self.assertEqual(result.final, total)
                found = {
                    tuple(next((m.value for m in path if m.chart == c), 0) for c in charts)
                    for path in result.ranked()
                }
                self.assertEqual(found, {v for v in valid if sum(v) == total})
        p = make_player(charts, [(1, calc.CAP, True)])
        self.assertFalse(Plan(p, p.current + 26, 2).run().paths)

    def test_gains_cutoff_and_fixed(self):
        p = example_player()
        goals = (Goal("new", 142, calc.CAP), Goal("new", 143, calc.CAP))
        plan = Plan(p, p.current + 21, goals=goals).run()
        self.assertEqual(plan.after, p.total(plan.fixed))
        self.assertEqual(plan.ranked()[0][:2], plan.fixed)
        self.assertTrue(all(p.total(path) == plan.final for path in plan.ranked()))
        with self.assertRaises(ValueError):
            Plan(p, p.current + 20, goals=[replace(goals[0], count=2)])
        with self.assertRaises(ValueError):
            Plan(p, p.current + 20, goals=[Goal("new", 140, combo.AP, 0)])
        self.assertEqual(
            Plan(p, p.current + 1, 1, [Goal("new", 140, combo.AP, 1)]).run().final, p.current + 1
        )

    def test_limits_and_optional(self):
        p = example()
        goal = Goal("old", 140, 1002000, 1, fixed=False)
        self.assertEqual(Plan(p, p.current + 1, goals=[goal]).after, p.current)
        move = calc.Move(p.charts[1], goal.score, calc.rating(140, goal.score))
        result = Plan(p, p.current + move.value - p.base[1], goals=[goal]).run()
        self.assertIn((move,), result.ranked())
        self.assertTrue(Plan(p, p.current + 1).run(seconds=0).partial)
        self.assertTrue(Plan(p, p.current + 1).run(budget=1).partial)
        self.assertEqual(ui.merge([goal], replace(goal, fixed=True)), [replace(goal, fixed=True)])
        p = make_player([calc.Chart(1, "new", 148, "A", "DX")])
        self.assertEqual(Plan(p, 330).run().ranked()[0][0].score, 1004999)
        self.assertEqual(Plan(p, 323).run().final, 330)

    def test_upgrade_in_and_out_of_best(self):
        charts = [calc.Chart(k, "new", 140, "Track", "DX MASTER") for k in range(16)]
        p = make_player(charts, [(k, 1000000 if k < 15 else 990000, False) for k in range(16)])
        plan = Plan(p, p.current + 1).run()
        self.assertEqual({m.chart.id for m in plan.upgrades}, set(range(16)))
        self.assertTrue(all(p.total((m,)) > p.current for m in plan.upgrades))
        chosen = Goal("new", 140, calc.CAP, 15)
        updated = Plan(p, p.current + 13, goals=[chosen]).run()
        self.assertGreater(updated.after, p.current)
        self.assertTrue(updated.paths)
        self.assertTrue(all(path[0].chart.id == 15 for path in updated.ranked()))

    def test_new_paths_from_fixed_goal(self):
        p = example(2)
        start = Plan(p, p.current + 1).run()
        custom = Goal("old", 140, 1000001, 0)
        updated = Plan(p, p.current + 1, goals=[custom]).run()
        self.assertTrue(updated.paths)
        self.assertNotIn(updated.ranked()[0], start.ranked())
        self.assertEqual(updated.ranked()[0][0].score, custom.score)

    def test_text_inputs(self):
        idx = songs()
        p = example()
        for alias in ("한국제목", "별명", "Title"):
            self.assertEqual(len(combo.parse_line(idx, p, alias + " / MASTER / SSS+")), 2)
        self.assertEqual(combo.parse_line(idx, p, "[ST] 별명 / MASTER / 100.1002%")[0].key, 1)
        self.assertEqual(
            combo.parse_line(idx, p, "구곡 / 13.8 / SSS+ / 2개"), [Goal("old", 138, calc.CAP, count=2)]
        )
        for bad in [
            "구곡 / 13.81 / SSS",
            "unknown / MASTER / S",
            "Title / MASTER / 101.001%",
            "신곡 / 12.1 / SS / 0",
        ]:
            with self.assertRaises(ValueError):
                combo.parse_line(idx, p, bad)

    def test_tree_many_steps_and_no_fake_cover(self):
        p = make_player([calc.Chart(k, "old", 140, "X" * 200, "DX MASTER") for k in range(7)])
        plan = Plan(p, 7 * 315, goals=[Goal("old", 140, calc.CAP, count=7)]).run()
        with patch("combo_tree.jacket") as draw:
            images = combo_tree.trees(plan, None, True)
            self.assertEqual(len(images), 2)
            draw.assert_not_called()
            for data in images:
                with Image.open(BytesIO(data)) as image:
                    self.assertLessEqual(image.width, 2150)
                    self.assertGreater(image.height, 420)


class Editor(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("combo.cached_stats", return_value={}))
        self.i = Mock(
            response=AsyncMock(), edit_original_response=AsyncMock(), followup=AsyncMock(), extras={}
        )
        self.i.user.id = 7
        self.index = songs()

    def editor(self, n, private=False):
        p = example(n)
        s = ui.Session(7, Plan(p, p.current + 1).run(), self.index, asyncio.Lock(), private, None)
        return ui.Editor(s)

    async def test_threshold_and_manual(self):
        for n in (7, 8, 9):
            ed = self.editor(n)
            with patch("combo_tree.trees", return_value=[b"png"]) as draw:
                await ed.recalc(self.i, [])
                self.assertEqual(len(ed.plan.paths), n)
                self.assertEqual(draw.called, n <= 8)
                if n > 8:
                    await ed.graph(self.i)
                    self.assertEqual(len(ed.plan.select(8, False)[0]), 8)
                    draw.assert_called_once()
                self.i.edit_original_response.assert_awaited()
        ed = self.editor(2)
        with patch("combo_ui.calculate", return_value=Plan(ed.plan.p, ed.plan.target).run(budget=1)):
            await ed.recalc(self.i, [])
            self.assertFalse(ed.images)

    async def test_private_and_controls(self):
        ed = self.editor(3, True)
        view = ui.Routes(ed.session)
        await view.create.callback(self.i)
        self.i.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
        self.i.response.edit_message.assert_not_called()
        self.i.edit_original_response.reset_mock()
        self.i.user.id = 8
        self.assertFalse(await ed.interaction_check(self.i))
        self.i.user.id = 7
        ed.images = [b"private"]
        ed.home()
        self.assertNotIn("결과 공유", [getattr(b, "label", "") for b in ed.children])
        await ed.share(self.i)
        self.i.edit_original_response.assert_not_called()
        await ed.constant(self.i)
        self.assertEqual(len(ed.to_components()), 5)
        for row in ed.to_components():
            self.assertLessEqual(len(row["components"]), 5)
            for item in row["components"]:
                self.assertLessEqual(len(item.get("options", [])), 25)
        ed.session.expires = 0
        self.assertFalse(await ed.interaction_check(self.i))

    async def test_bulk_and_edit(self):
        ed = self.editor(3)
        with self.assertRaisesRegex(ValueError, "2번째"):
            await ed.bulk(self.i, "Title / MASTER / SSS+\ninvalid")
        await ed.bulk(self.i, "[DX] Title / MASTER / SSS+\n별명 / MASTER / 100.4000%")
        self.assertEqual(len(ed.pending), 1)
        self.assertEqual(len(ed.batch), 1)
        ed.batch[2] = ed.pending.pop()[1][1]
        await ed.resolve(self.i)
        self.assertEqual(len(ed.plan.fixed), 2)
        self.assertGreater(ed.plan.after, ed.plan.target)
        await ed.manage(self.i, "0")
        await ed.children[1].callback(self.i)
        self.assertEqual(len(ed.plan.fixed), 1)
        await ed.choose_goal(self.i, ed.plan.goals[0], 0)
        await ed.children[2].callback(self.i)
        await ed.children[1].callback(self.i)
        self.assertFalse(ed.plan.fixed)
        self.assertTrue(ed.plan.optional)

    async def test_refresh_and_changed_profile_block_share(self):
        ed = self.editor(2)
        ed.images = [b"old"]
        ed.session.refresh = Mock(return_value=(example(3), self.index))
        await ed.share(self.i)
        self.assertNotIn("attachments", self.i.edit_original_response.call_args.kwargs)
        self.assertTrue(self.i.followup.send.call_args.kwargs["ephemeral"])
        ed.session.refresh.assert_called_once()

    async def test_clicks_coalesced(self):
        ed = self.editor(4)
        with patch("combo_ui.calculate", wraps=ui.calculate) as compute:
            await asyncio.gather(ed.recalc(self.i, []), ed.recalc(self.i, []))
            self.assertEqual(compute.call_count, 1)
        await ed.share(self.i)
        self.assertTrue(self.i.edit_original_response.call_args.kwargs["attachments"])
