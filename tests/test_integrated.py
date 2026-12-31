"""Regression tests for public replies, opt-in reports and personal data freshness."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import os
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch, MagicMock

from PIL import Image
import requests

import distribution as stats
import interactions as ui
import maimai_ui
import maimai_image as art
import maishift as api
from test_maimai import SHEET, SONG


def interaction():
    return Mock(
        response=Mock(
            defer=AsyncMock(),
            send_message=AsyncMock(),
            edit_message=AsyncMock(),
            is_done=Mock(return_value=True),
        ),
        followup=AsyncMock(),
        edit_original_response=AsyncMock(),
        delete_original_response=AsyncMock(),
        command=Mock(qualified_name="딱코계산"),
        message=None,
        guild_id=None,
        channel_id=5,
        user=Mock(id=7, display_name="tester"),
        extras={},
        data={"options": [dict(name="핸들", value="secretHandle"), dict(name="목표레이팅", value=16000)]},
    )


class Reports(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ui._sent.clear()
        ui._reports.clear()
        env = patch.dict(os.environ, BOT_DEVELOPER_ID="42", DISCORD_TOKEN="testonly")
        commit = patch("interactions.commit", return_value="test")
        commit.start()
        self.addCleanup(commit.stop)
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(ui._sent.clear)
        self.addCleanup(ui._reports.clear)

    async def test_concurrent_retry_owner_and_redaction(self):
        i = interaction()
        await ui.start(i)
        ui.trace("HTTP 502 · 1/2")
        ui.trace("Authorization: Bearer hidden")
        ui.trace("https://example.org/?code=private")
        ui.trace("testonly")
        await ui.failure(i, RuntimeError("secretMessage"), button="계산")
        v = i.edit_original_response.call_args.kwargs["view"]
        admin = Mock(send=AsyncMock(side_effect=[OSError(), None]))
        i.client.get_user.return_value = admin
        i.user.id = 2
        await v.send.callback(i)
        admin.send.assert_not_called()
        i.user.id = 7
        await v.send.callback(i)
        self.assertFalse(v.sent)
        await asyncio.gather(v.send.callback(i), v.send.callback(i))
        await v.send.callback(i)
        self.assertEqual(admin.send.await_count, 2)
        self.assertTrue(v.sent)
        self.assertNotIn(v.key, ui._reports)
        msg = admin.send.call_args.args[0]
        for s in ["secretHandle", "secretMessage", "hidden", "private", "testonly"]:
            self.assertNotIn(s, msg)
        for s in ["딱코계산", "HTTP 502", "목표레이팅=16000", v.key, "KST", "RuntimeError"]:
            self.assertIn(s, msg)
        self.assertIsNone(i.edit_original_response.call_args.kwargs["view"])
        self.assertIn(ui.GENERIC, i.edit_original_response.call_args.kwargs["content"])

    async def test_context_and_bounds(self):
        async def report(label):
            i = interaction()
            await ui.start(i)
            await asyncio.to_thread(ui.trace, label)
            await ui.failure(i, ui.Problem("오류"))
            return i.edit_original_response.call_args.kwargs["view"]

        a, b = await asyncio.gather(report("AAA"), report("BBB"))
        self.assertIn("AAA", ui._reports[a.key][1])
        self.assertNotIn("BBB", ui._reports[a.key][1])
        await b.on_timeout()
        self.assertNotIn(b.key, ui._reports)
        for _ in range(65):
            ui.Report(7, "x", "y")
        self.assertEqual(len(ui._reports), 64)
        i = interaction()
        await a.send.callback(i)
        i.response.edit_message.assert_awaited_once()
        i.client.get_user.assert_not_called()

    def test_embed_uses_arcade_and_unique_footer(self):
        import bot

        name = "d" * 64 + ".png"
        song = dict(SONG, imageName=name, aliases=["곡제목", "별 명"], file_aliases=["별명", "추가"])
        s = dict(SHEET, ko="곡제목", chartId=11, jacketUrl="https://example.org/not-used")
        embed = bot.make_song_embed(song, s, None)
        self.assertEqual(embed.thumbnail.url, art.COVER + name)
        self.assertEqual(embed.description, "Artist")
        self.assertEqual(embed.footer.text, "곡제목 · 별 명 · 추가")
        self.assertTrue(embed.url.endswith("/11"))

    async def test_public_notes_and_private_controls(self):
        import bot

        v = bot.SongResultView(user_id=42, current_chart=SONG, current_p1_sheet=SHEET)
        i = interaction()
        self.assertFalse(await v.interaction_check(i))
        i.data["custom_id"] = v.note_scores.custom_id
        self.assertTrue(await v.interaction_check(i))
        with (
            patch("maishift.request", side_effect=AssertionError),
            patch.dict(os.environ, MAISHIFT_API_KEY=""),
        ):
            await v.note_scores.callback(i)
        i.response.defer.assert_awaited_once_with(thinking=True, ephemeral=False)
        i.followup.send.assert_not_called()
        self.assertIn("attachments", i.edit_original_response.call_args.kwargs)
        i.delete_original_response.assert_not_called()
        i.response.edit_message.assert_not_called()
        pages = maimai_ui.Pages(stats.Result("test", "", []), 42, private=True)
        i.data["custom_id"] = pages.full.custom_id
        self.assertFalse(await pages.interaction_check(i))
        pages.private = False
        self.assertTrue(await pages.interaction_check(i))

    async def test_personal_records_stay_on_private_original(self):
        import bot

        i = interaction()
        data = dict(handle="test", rating=0, syncedAt="test", records=[], best={"old": [], "new": []})
        with patch("maishift.target_player", return_value=data):
            await bot.tree.get_command("마이시프트").get_command("기록").callback(i)
        i.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
        self.assertEqual(i.edit_original_response.call_args.kwargs["attachments"][0].filename, "records.txt")
        i.followup.send.assert_not_called()
        i.delete_original_response.assert_not_called()

    async def test_live_board_keeps_original_command(self):
        import bot

        i = interaction()
        with (
            patch("bot.get_gameplaza_machine_statuses", return_value=[]),
            patch("bot.build_gameplaza_thumbnail_board", return_value=BytesIO(b"board")),
            patch("bot.build_gameplaza_live_embed", return_value=Mock()) as build,
        ):
            await bot.gameplaza_live.callback(i)
        i.response.defer.assert_awaited_once_with(thinking=True, ephemeral=False)
        reply = i.edit_original_response.call_args.kwargs
        self.assertIs(reply["embed"], build.return_value)
        self.assertEqual(reply["attachments"][0].filename, "gameplaza_live.jpg")
        i.followup.send.assert_not_called()
        i.delete_original_response.assert_not_called()

    async def test_unlinked_and_manual(self):
        import bot

        i = interaction()
        index = Mock(songs=[dict(SONG, sheets=[dict(SHEET, chartId=1)])])
        with patch.object(bot, "_song_lookup", index), patch("maishift.load", return_value=None), patch("maishift.player", return_value=None):
            await bot.tree.get_command("달성률분포").callback(i)
        i.response.send_message.assert_not_called()
        i.delete_original_response.assert_not_called()
        i.followup.send.assert_awaited_once_with(stats.MANUAL, ephemeral=True, wait=True)
        i = interaction()
        with (
            patch("maishift.target_player", side_effect=AssertionError),
            patch("maishift.public", return_value={"charts": [], "band": {"from": 15500, "to": 15750}}),
        ):
            await maimai_ui.distribute(i, index, "14.1~14.2", "15500", "15750", "SSS+", "new")
        i.response.defer.assert_awaited_once_with(thinking=True, ephemeral=False)
        i.edit_original_response.assert_awaited_once()
        i.delete_original_response.assert_not_called()
        i.followup.send.assert_not_called()

    async def test_large_distribution_falls_back_to_linked_list(self):
        i = interaction()
        rows = [(SONG, dict(SHEET, chartId=n), 50, False, 10, 10) for n in range(1, 1002)]
        result = stats.Result("wide", "", rows)
        with (
            patch("distribution.query", return_value=result),
            patch("maimai_image.list_page", return_value=(b"partial", 7)) as render,
        ):
            await maimai_ui.distribute(i, Mock(), "14.1~14.2", "15500", "15750", "SSS+", "new")
        render.assert_called_once_with(result, 0, 8 << 20, top15=True)
        payload = i.edit_original_response.call_args.kwargs
        self.assertNotIn("attachments", payload)
        self.assertIn("1 / 101", payload["embed"].footer.text)
        view = payload["view"]
        view.page = 99
        await view.next.callback(i)
        last = i.response.edit_message.call_args.kwargs["embed"]
        self.assertEqual(len(last.fields), 1)
        self.assertIn(f"[Title]({api.BASE}/songs/1001)", last.fields[0].value)
        self.assertIn("14.1 ██████░░░░░░", last.fields[0].value)
        self.assertIn("50.00%** (n=10)", last.fields[0].value)
        i.followup.send.assert_not_called()

    async def test_private_distribution_never_edits_public_embed(self):
        i = interaction()
        result = stats.Result("private", "", [(SONG, SHEET, 50, False, 10, 10)], "hidden")
        with (
            patch("maishift.shareable_player", return_value=({"version": 26}, True)),
            patch("maishift.current_index", return_value=Mock()),
            patch("distribution.filters"),
            patch("distribution.query", return_value=result),
        ):
            await maimai_ui.distribute(i, Mock())
        i.edit_original_response.assert_awaited_once_with(content="실행자에게만 보이는 응답입니다.", embed=None, view=None)
        self.assertTrue(i.followup.send.call_args.kwargs["ephemeral"])
        self.assertEqual(i.followup.send.call_args.kwargs["file"].filename, "top15.png")
        self.assertTrue(i.followup.send.call_args.kwargs["view"].private)


class Freshness(unittest.TestCase):
    def test_expired_or_stale_never_served_on_failure(self):
        for stale, age in ((True, 0), (False, 1200)):
            old = dict(version=26, stale=stale)
            session = dict(data=old, cached=time.time() - age, expires=time.time() + 3600, access="unused")
            with (
                patch.dict(os.environ, MAISHIFT_PLAYER_TTL="600"),
                patch("maishift.load", return_value=session),
                patch("maishift.save") as save,
                patch("maishift.request", side_effect=api.Unavailable("오류")),
            ):
                with self.assertRaisesRegex(api.Unavailable, "최신 개인"):
                    api.player(7)
                self.assertIs(session["data"], old)
                save.assert_not_called()

    def test_repair_older_snapshot_only(self):
        cache = (1, dict(version=26))
        with (
            patch("maishift.target_player", side_effect=[dict(version=25), dict(version=26)]) as player,
            patch("maimai_db.cache", return_value=cache),
            patch("maimai_db.refresh") as refresh,
        ):
            self.assertEqual(api.compatible_player(7)["version"], 26)
            self.assertTrue(player.call_args.kwargs["refresh"])
            refresh.assert_not_called()
        with (
            patch("maishift.target_player", return_value=dict(version=27)) as player,
            patch("maimai_db.cache", side_effect=[cache, cache, (1, dict(version=27))]),
            patch("maimai_db.refresh") as refresh,
            patch("maishift._next_repair", 0),
        ):
            self.assertEqual(api.compatible_player(7)["version"], 27)
            player.assert_called_once()
            refresh.assert_called_once_with(version_only=True)
        for data, version, why in [
            (dict(version=26, stale=True), 26, "최신 개인"),
            (dict(version=26), None, "정보가 없습니다"),
            (dict(version=25), 26, "다릅니다"),
        ]:
            with (
                patch("maishift.target_player", return_value=data),
                patch("maimai_db.cache", return_value=(1, dict(version=version))),
                patch("maishift._next_repair", float("inf")),
                self.assertRaisesRegex(ui.Problem, why),
            ):
                api.compatible_player(7)

    def test_parallel_failure_is_one_request(self):
        started = threading.Event()
        waiting = threading.Event()

        @api.coalesced
        def read(handle, refresh=False):
            started.set()
            self.assertTrue(waiting.wait(3))
            raise api.Unavailable("조회 실패")

        with (
            patch("maishift.trace", side_effect=lambda line: waiting.set()) as shared,
            ThreadPoolExecutor(2) as pool,
        ):
            one = pool.submit(read, handle="sample")
            self.assertTrue(started.wait(3))
            two = pool.submit(read, "sample")
            for job in (one, two):
                with self.assertRaises(api.Unavailable):
                    job.result()
            shared.assert_called_once()
        self.assertIsNot(one.exception(), two.exception())

    def test_request_budget(self):
        with (
            patch.dict(os.environ, MAISHIFT_API_KEY="test"),
            patch("maishift.pace"),
            patch("time.sleep") as sleep,
            patch("requests.request") as get,
        ):
            get.return_value = Mock(status_code=502, headers={})
            with self.assertRaisesRegex(api.Unavailable, "일시적"):
                api.request("v1/me?region=intl", 5)
            self.assertEqual(get.call_count, 2)
            sleep.assert_called_once_with(1)
            get.side_effect = [
                Mock(status_code=502, headers={"Retry-After": "60"}),
                Mock(status_code=200, headers={}),
            ]
            api.request("v1/songs?region=intl", 10)
            sleep.assert_called_with(60)

    def test_independent_chart_filters(self):
        songs = [
            dict(
                SONG,
                sheets=[
                    dict(SHEET, chartId=i, internalLevelValue=14.6 if i == 4 else 14.1) for i in range(1, 5)
                ],
            )
        ]
        data = dict(
            best=dict(new=[2], old=[]),
            records=[dict(chartId=k, achievement=v) for k, v in [(1, 1005000), (2, 1004999), (3, 900000)]],
        )
        with patch("maishift.public", return_value={"band": {"from": 15500, "to": 15750}, "charts": []}):
            for preset, include, expected in [
                (True, False, [3, 4]),
                (True, True, [2, 3, 4]),
                (False, False, [1, 2, 3, 4]),
            ]:
                r = stats.query(
                    songs,
                    data,
                    stats.filters(None, "14.1~14.6", "15500", "15750"),
                    preset=preset,
                    include_updated=include,
                )
                self.assertEqual([x[1]["chartId"] for x in r.rows], expected)
            with self.assertRaisesRegex(ValueError, "조건에 맞는"):
                stats.query(songs, data, ({"new": (151, 156)}, 15500, 15750, "SSS+"), preset=True)

    def test_shared_cover(self):
        name = "a" * 64 + ".png"
        raw = BytesIO()
        Image.new("RGB", (200, 90), "red").save(raw, "PNG")
        response = MagicMock()
        response.__enter__.return_value.status_code = 200
        response.__enter__.return_value.raw.read.return_value = raw.getvalue()
        art._download.cache_clear()
        self.addCleanup(art._download.cache_clear)
        with (
            patch("requests.get", return_value=response) as get,
            patch.dict(os.environ, MAIMAI_ALLOWED_COVERS=name),
        ):
            self.assertIsNone(art.cover("../" + name))
            self.assertIsNone(art.cover("b" * 64 + ".png"))
            os.environ["MAIMAI_ALLOWED_COVERS"] = "*"
            with ThreadPoolExecutor(4) as pool:
                pics = list(pool.map(art.cover, [name] * 8))
            get.assert_called_once()
            self.assertEqual(get.call_args.args[0], art.cover_url(name))
            self.assertTrue(all(pic is pics[0] and pic.size == (164, 164) for pic in pics))
            art._download.cache_clear()
            get.side_effect = requests.Timeout
            self.assertIsNone(art.cover(name))
