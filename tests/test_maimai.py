import asyncio
from io import BytesIO
import os
from pathlib import Path
import sqlite3
import tempfile
from contextlib import closing
import unittest
from unittest.mock import patch, Mock, AsyncMock

from cryptography.fernet import Fernet
from PIL import Image, ImageColor, ImageDraw

import distribution as stats
import maimai_db as db
import maimai_image as art
import maimai_ui as ui
import maishift as api
from song_filter import SongModal, build_result, SongFilterView, save_preset, preset
from song_search import search_chart
from song_lookup import SongLookup

SHEET = dict(
    type="dx",
    difficulty="master",
    internalLevelValue=14.1,
    regions={"intl": True},
    noteCounts=dict(tap=685, hold=40, slide=91, touch=24, **{"break": 87}),
    level="14",
    version="CiRCLE",
    era="new",
)
SONG = dict(
    songId="a",
    title="Title",
    artist="Artist",
    imageName="missing",
    version="CiRCLE",
    category="maimai",
    sheets=[SHEET],
)
REMOTE = dict(
    id=20,
    title="Ｔitle",
    artist="Artist",
    type="DX",
    titleTranslations={"ko": "곡제목"},
    version=26,
    charts=[
        dict(id=33, difficulty="MASTER", level="14+", internalLevel=148, internalLevelSource="community")
    ],
)


def merged(songs, remote, prior=None):
    items, issues = db.merge(songs, dict(region="intl", version=26, songs=remote), None, prior or {})
    return [*items, issues]


class Mapping(unittest.TestCase):
    def test_types_and_intl(self):
        dx, st, utage = (
            dict(SHEET, regions={"intl": False}),
            dict(SHEET, type="std"),
            dict(SHEET, type="utage"),
        )
        song, issues = merged(
            [dict(SONG, sheets=[dx, st, utage])],
            [
                REMOTE,
                dict(REMOTE, type="STANDARD", id=21, version=24, charts=[dict(REMOTE["charts"][0], id=34)]),
            ],
        )
        self.assertFalse(issues)
        a, b, c = song["sheets"]
        self.assertEqual(
            (a["chartId"], a["internalLevelValue"], a["era"], b["chartId"], b["era"]),
            (33, 14.8, "new", 34, "old"),
        )
        self.assertNotIn("chartId", c)
        self.assertEqual(SongLookup([song], []).autocomplete("곡제")[0]["name"], "[DX] Title")
        self.assertEqual(search_chart(songs=[song], era="old")[0]["sheets"], [b])

    def test_collision_and_prior_id(self):
        for rows in ([dict(REMOTE, artist="other")], [REMOTE, dict(REMOTE, id=24)]):
            song, issues = merged([SONG], rows)
            self.assertTrue(issues)
            self.assertNotIn("chartId", song["sheets"][0])
        a, b, issues = merged([SONG, dict(SONG, songId="b")], [REMOTE], {("a", "dx", "master"): (20, 33)})
        self.assertEqual(a["sheets"][0]["chartId"], 33)
        self.assertNotIn("chartId", b["sheets"][0])
        self.assertTrue(issues)


class Database(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(db, "DB", Path(tmp.name) / "test.db"))
        self.enterContext(
            patch.dict(
                os.environ, dict(MAISHIFT_API_KEY="", MAISHIFT_TOKEN_KEY=Fernet.generate_key().decode())
            )
        )
        self.enterContext(patch.object(api, "profiles", {}))
        db.migrate()
        db.save_cache("manifest", dict(charts=[], songs={}))
        self.enterContext(patch("maimai_db.get_data", return_value=([SONG], 0)))

    async def test_cached_combo_stats_only(self):
        import combo
        row=dict(chartId=42,players=15,suppressed=False)
        db.save_cache("stats/level-charts?level=14&rating=15500-15750",
                      dict(band={"from":15500,"to":15750},charts=[row,dict(chartId=43,suppressed=True)]))
        with patch("maishift.request",side_effect=AssertionError):
            self.assertEqual(combo.cached_stats(15500),{42:row})
            self.assertFalse(combo.cached_stats(15750))
            with patch.dict(os.environ,MAISHIFT_STATS_TTL="0"):
                self.assertFalse(combo.cached_stats(15500))

    async def test_alias_preset_backup_and_failure(self):
        db.refresh()
        uid, name, _ = db.alias_change("a", "  밀크   스타 ", 1)
        self.assertEqual(name, "밀크 스타")
        self.assertTrue(db.index().autocomplete("밀크스"))
        for invalid in ["", "@everyone", "<@123>", "x" * 41, "밀크스타", "abc\u200f"]:
            with self.assertRaises(ValueError):
                db.alias_change("a", invalid, 2)
        db.alias_change(None, "새별명", 3, uid)
        view = SongFilterView(42, None)
        view.state.p2_difficulties = {"master"}
        view.state.era = "new"
        save_preset(42, view.state)
        self.assertEqual(view.state, SongFilterView(42, None).state)
        self.assertNotEqual(view.state, preset(9))
        buttons = [b.label for b in view.children]
        self.assertIn("프리셋 저장", buttons)
        self.assertNotIn("프리셋 초기화", buttons)
        modal = SongModal(view)
        self.assertEqual([o.value for o in modal.children[3].component.options if o.default], ["new"])
        self.assertTrue(SongModal(view, True).children[2].component.options[3].default)
        db.refresh()
        self.assertTrue(Path(str(db.DB) + ".bak").exists())
        self.assertEqual(len(search_chart(songs=db.index().songs, **build_result(view.state))), 1)
        with patch("maimai_db.get_data", return_value=([], 0)), self.assertRaises(ValueError):
            db.refresh()
        with closing(sqlite3.connect(str(db.DB) + ".lock")) as lock:
            lock.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError):
                db.refresh()
        self.assertTrue(db.index().autocomplete("새별명"))
        db.alias_change(None, None, 3, uid)
        self.assertFalse(db.index().autocomplete("새별명"))
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("select action from history").fetchall(), [("create",), ("edit",), ("remove",)]
            )

    async def test_filter_submit_and_privacy(self):
        i = Mock(message=None)
        i.user.id = 10
        i.response = AsyncMock()
        draw = AsyncMock()
        view = SongFilterView(10, draw)
        modal = SongModal(view)
        components = modal.to_dict()["components"]
        self.assertEqual(len(components), 5)
        for item, val in zip(components, [["maimai"], ["dx"], ["master"], ["new"], "13.9~14.2"]):
            item["component"]["values" if isinstance(val, list) else "value"] = val
        modal._refresh(i, components, {})
        await modal.on_submit(i)
        self.assertFalse(i.response.send_message.call_args.kwargs.get("ephemeral", False))
        self.assertNotIn("13.9", i.response.send_message.call_args.args[0])
        await view.details.callback(i)
        self.assertTrue(i.response.send_message.call_args.kwargs["ephemeral"])
        self.assertIn("13.9", i.response.send_message.call_args.args[0])
        self.assertEqual(view.state.era, "new")
        self.assertEqual(view.state.diff_min, 13.9)
        await view.submit.callback(i)
        self.assertEqual(draw.call_args.args[1]["era"], "new")

    async def test_throttle_cache_and_merge(self):
        r = Mock(status_code=200)
        r.json.return_value = {"region": "intl", "songs": [REMOTE], "version": 26}
        with (
            patch.dict(os.environ, MAISHIFT_API_KEY="fixture"),
            patch("maishift.pace") as pace,
            patch(
                "requests.request", side_effect=[Mock(status_code=429, headers={"Retry-After": "12"}), r]
            ) as get,
        ):
            hits = await asyncio.gather(*(asyncio.to_thread(api.public, "songs", 10, 60) for _ in range(4)))
            self.assertTrue(all(h == r.json.return_value for h in hits))
            self.assertEqual(get.call_count, 2)
            pace.assert_any_call(0, 12)
        with patch("maishift.request", side_effect=api.Unavailable()):
            self.assertEqual(api.public("songs", 10, 0), hits[0])

    def test_refresh_errors_are_safe(self):
        with (
            patch.dict(os.environ, MAISHIFT_API_KEY="test"),
            patch("maishift.pace"),
            patch("maishift.time.sleep"),
        ):
            for failure, reason in [
                (Mock(status_code=500), "HTTP 500"),
                (api.requests.Timeout("private"), "응답 시간 초과"),
            ]:
                with (
                    patch("requests.request", side_effect=[failure] * 3),
                    self.assertRaises(api.Unavailable) as exc,
                ):
                    api.public("songs", 10, 60, True, pending={})
                self.assertEqual(exc.exception.reason, reason)
                self.assertNotIn("private", str(exc.exception))

    def test_song_request_retry_limit_and_errors(self):
        path = "v1/songs?region=intl"
        with (
            patch.dict(os.environ, MAISHIFT_API_KEY="secret_fixture"),
            patch("maishift.pace") as pace,
            patch("requests.request") as get,
            patch("maishift.time.sleep") as sleep,
            self.assertLogs(level="INFO") as logs,
        ):
            get.side_effect = [Mock(status_code=n, headers={}) for n in (502, 503, 504)]
            with self.assertRaises(api.Unavailable) as error:
                api.request(path, 10)
            self.assertEqual(get.call_count, 3)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])
            self.assertIn("외부 서버 오류 (HTTP 504)", error.exception.catalogue_message())
            for status, category in [(401, "인증"), (403, "권한"), (429, "호출 한도"), (502, "외부 서버")]:
                get.reset_mock()
                sleep.reset_mock()
                get.side_effect = [Mock(status_code=status, headers={"Retry-After": "90"})]
                with self.assertRaises(api.Unavailable) as error:
                    api.request(path, 10)
                self.assertEqual(get.call_count, 1)
                sleep.assert_not_called()
                self.assertIn(category, error.exception.catalogue_message())
            pace.assert_any_call(0, 90)
            good = Mock(status_code=200)
            good.json.return_value = {"region": "intl"}
            get.side_effect = [Mock(status_code=503, headers={"Retry-After": "5"}), good]
            self.assertEqual(api.request(path, 10), good.json.return_value)
            sleep.assert_called_once_with(5)
        self.assertNotIn("secret_fixture", str(logs.output))
        self.assertIn("시도 3/3", str(logs.output))
        self.assertEqual(api.retry_seconds("invalid"), 0)
        with patch("maishift.time.time", return_value=0):
            self.assertEqual(api.retry_seconds("Thu, 01 Jan 1970 00:00:05 GMT"), 5)

    async def test_failed_scheduled_refresh_preserves_catalogue_and_waits(self):
        with patch.dict(os.environ, DISCORD_TOKEN="test", BOT_DEVELOPER_ID="1"):
            import bot

        db.save_cache("songs", dict(region="intl", version=26, songs=[REMOTE]))
        db.refresh()
        db.alias_change("a", "별명테스트", 11)
        save_preset(11, SongFilterView(11, None).state)
        with db.connect() as conn:
            conn.execute("UPDATE state SET value='1' WHERE key='updated'")

        def snapshot():
            with db.connect() as conn:
                return [
                    conn.execute("SELECT * FROM " + table).fetchall()
                    for table in ("songs", "sheets", "cache", "aliases", "history", "presets", "state")
                ]

        before = snapshot()
        with (
            patch.dict(os.environ, MAISHIFT_API_KEY="test", MAISHIFT_SONG_TTL="0"),
            patch("maishift.request", side_effect=api.Unavailable("hidden", reason="HTTP 502")) as get,
            patch("maimai_db.get_data", return_value=([dict(SONG, title="changed")], 0)),
            patch("maishift.configured", return_value=False),
            patch.object(bot.client, "is_closed", side_effect=[False, False, True]),
            patch.object(bot, "_song_lookup", None),
            patch("asyncio.sleep", new_callable=AsyncMock),
            self.assertLogs(level="WARNING") as logs,
        ):
            await bot.keep_song_lookup_updated()
            get.assert_called_once()
            self.assertIn("HTTP 502", str(logs.output))
            self.assertNotIn("hidden", str(logs.output))
            self.assertEqual(snapshot(), before)
            self.assertTrue(bot._song_lookup.autocomplete("곡제목"))
            self.assertEqual(bot._song_lookup.songs[0]["sheets"][0]["chartId"], 33)
            with self.assertRaises(api.Unavailable):
                db.refresh(force=True, report=True)
            self.assertEqual(snapshot(), before)

    async def test_pkce_and_private_cache(self):
        with patch.dict(
            os.environ,
            MAISHIFT_REDIRECT_URI="https://example.org/cb",
            MAISHIFT_CLIENT_ID="test",
            MAISHIFT_API_KEY="test",
        ):
            state, url = api.start(2)
            self.assertIn("code_challenge_method=S256", url)
            with self.assertRaises(ValueError):
                api.consume(state, 1, "abc")
            with self.assertRaises(api.web.HTTPBadRequest):
                await api.callback(Mock(query={"state": "bad", "code": "abc"}))
            await api.callback(Mock(query={"state": state, "code": "abc"}))
            item = api.consume(state, 2, api.pending[state]["pin"])
            with self.assertRaises(ValueError):
                api.consume(state, 2, "abc")
            with patch(
                "maishift.request",
                side_effect=[
                    dict(access_token="secret_access", refresh_token="secret_refresh", expires_in=1),
                    dict(playerId="u1"),
                ],
            ):
                api.finish(item)
        with patch(
            "maishift.request",
            side_effect=[
                dict(access_token="new", refresh_token="rotated", expires_in=7200),
                dict(playerId="u1", profile=dict(rating=15700)),
                dict(region="intl", version=26, syncedAt="stamp", records=[], best={}),
            ],
        ) as get:
            self.assertEqual(api.player(2)["rating"], 15700)
            self.assertEqual(api.player(2)["rating"], 15700)
            self.assertEqual(get.call_count, 3)
        self.assertIsNone(api.player(1))
        self.assertEqual(api.load(2)["refresh"], "rotated")
        with api.users() as conn:
            self.assertNotIn(b"rotated", conn.execute("SELECT secret FROM accounts").fetchone()[0])
        with self.assertRaises(ValueError):
            api.save(7, api.load(2))
        with patch("maishift.request"):
            api.unlink(2)
        self.assertIsNone(api.load(2))

    async def test_revoke_and_cache_lifetime(self):
        import time

        session = dict(
            id="fixture",
            access="a",
            refresh="r",
            expires=time.time() + 3600,
            cached=0,
            data=dict(version=26, records=[]),
        )
        api.save(4, session)
        with patch("maishift.request", side_effect=api.Unavailable):
            api.expire_records()
            self.assertNotIn("data", api.load(4))
        for status, error, delete in [
            (401, {"code": "invalid_api_key"}, False),
            (401, {"code": "invalid_token"}, True),
            (400, "invalid_grant", True),
        ]:
            response = Mock(status_code=status)
            response.json.return_value = {"error": error}
            api.save(4, dict(session, expires=0 if status == 400 else session["expires"]))
            with (
                patch.dict(os.environ, MAISHIFT_API_KEY="test"),
                patch("requests.request", return_value=response),
            ):
                with self.assertRaises(ValueError):
                    api.player(4)
            self.assertEqual(api.load(4) is None, delete)
        api.save(4, session)
        with patch("maishift.request", side_effect=api.Revoked):
            api.expire_records()
        self.assertIsNone(api.load(4))

    def public_data(self):
        profile = dict(handle="example", region="intl", profile=dict(rating=319))
        records = dict(
            handle="example",
            region="intl",
            syncedAt="2026-12-01T00:00:00Z",
            version=26,
            best=dict(new=[33], old=[]),
            records=[
                dict(
                    chartId=33,
                    internalLevel=148,
                    title="Title",
                    difficulty="MASTER",
                    type="DX",
                    combo="PLAYED",
                    achievement=1000000,
                    rating=319,
                )
            ],
        )
        return profile, records

    def test_profile_urls(self):
        for value in (
            "example",
            "@example",
            api.BASE + "/profile/example/",
            api.BASE + "/ko/profile/%65xample?region=jp#records",
        ):
            self.assertEqual(api.parse_handle(value), "example")
        for value in (
            " ",
            "x" * 33,
            "../me",
            api.BASE + "/profile/%2F",
            api.BASE + "/profile/..",
            api.BASE + ".example/profile/x",
            api.BASE + "/songs/x",
            "https://[x",
        ):
            with self.assertRaises(ValueError):
                api.parse_handle(value)

    async def test_public_only_with_api_key_and_coalescing(self):
        responses = []
        for data in self.public_data():
            r = Mock(status_code=200)
            r.json.return_value = data
            responses.append(r)
        with (
            patch.dict(os.environ, {"MAISHIFT_API_KEY": "test"}, clear=True),
            patch("requests.request", side_effect=responses) as get,
            patch("maishift.load", side_effect=AssertionError),
            patch("maishift.pace") as pace,
        ):
            results = await asyncio.gather(
                *(
                    asyncio.to_thread(api.target_player, uid, handle=api.BASE + "/profile/example")
                    for uid in range(5)
                )
            )
            self.assertTrue(all(d["handle"] == "example" and d["rating"] == 319 for d in results))
            self.assertEqual([c.args[0] for c in pace.call_args_list], [5, 10])
            for call, suffix in zip(get.call_args_list, ("", "/records")):
                self.assertEqual(
                    call.args[1], api.BASE + "/api/v1/profiles/example" + suffix + "?region=intl"
                )
                self.assertEqual(call.kwargs["headers"], {"X-API-Key": "test"})
            with patch("maishift.time.monotonic", return_value=api.profiles["example"][0] + 61):
                api.expire_profiles()
                self.assertFalse(api.profiles)

    def test_mention_no_token_access(self):
        user = Mock(id=43)
        with patch("maishift.player", return_value=None) as own:
            self.assertIsNone(api.target_player(7))
            own.assert_called_once_with(7, refresh=False)
        with self.assertRaisesRegex(ValueError, "하나만"):
            api.target_player(7, user, "example")
        with self.assertRaisesRegex(ValueError, "직접 입력"):
            api.target_player(7, user)
        api.save(43, dict(id="owner", handle="example", access="private", refresh="private"))
        with api.users() as conn:
            self.assertNotIn(b"example", conn.execute("SELECT handle FROM mentions").fetchone()[0])
        with (
            patch("maishift.load", side_effect=AssertionError),
            patch("maishift.request", side_effect=self.public_data()) as request,
        ):
            self.assertEqual(api.target_player(7, user)["rating"], 319)
            self.assertEqual(request.call_count, 2)
            for call in request.call_args_list:
                self.assertEqual(len(call.args), 2)
                self.assertFalse(call.kwargs)
        with patch("maishift.request"):
            api.unlink(43)
        with self.assertRaisesRegex(ValueError, "직접 입력"):
            api.target_player(7, user)

    def test_no_private_fallback(self):
        profile, records = self.public_data()
        for status in (403, 404):
            response = Mock(status_code=status)
            response.json.return_value = {"error": {"code": "not_public"}}
            with (
                patch.dict(os.environ, MAISHIFT_API_KEY="test"),
                patch("requests.request", return_value=response),
                self.assertRaisesRegex(ValueError, "비공개"),
            ):
                api.target_player(7, handle="example")
        for bad in (
            dict(records, records=[]),
            dict(records, region="jp"),
            dict(records, handle="other"),
        ):
            with (
                patch("maishift.request", side_effect=[profile, bad]),
                self.assertRaisesRegex(ValueError, "비공개"),
            ):
                api.target_player(7, handle="example")
        self.assertFalse(api.profiles)

    async def test_automatic_public_distribution(self):
        with patch.dict(os.environ, DISCORD_TOKEN="test", BOT_DEVELOPER_ID="1"):
            import bot
        profile, records = self.public_data()
        profile["profile"]["rating"] = 15740
        records.update(
            best=dict(new=list(range(15)), old=list(range(15, 50))),
            records=[dict(records["records"][0], chartId=k, rating=312 if k < 15 else 318)
                     for k in range(50)],
        )
        i = Mock(response=AsyncMock(), followup=AsyncMock(),edit_original_response=AsyncMock(), delete_original_response=AsyncMock())
        i.user.id = 7
        api.save(43, dict(id="owner", handle="example"))
        db.save_cache("songs", dict(region="intl",version=26,songs=[REMOTE]))
        song = dict(SONG, sheets=[
            dict(SHEET, chartId=51, era="old", internalLevelValue=14.2),
            dict(SHEET, chartId=52, era="new", difficulty="expert", internalLevelValue=14.0),
        ])
        with (
            patch.object(bot, "_song_lookup", SongLookup([song], [])),
            patch("maishift.request", side_effect=[profile, records]),
            patch("maishift.public", side_effect=[
                dict(band={"from": a, "to": a+250}, charts=[]) for a in (15500, 15750)
            ]),
        ):
            await bot.tree.get_command("달성률분포").callback(i, options=False, user=Mock(id=43))
            result = i.edit_original_response.call_args.kwargs["view"].result
            self.assertEqual(result.handle, "example")
            self.assertIn("15740~15990", result.header)
            footer = ui.distribution_embed(result, 0).footer.text
            self.assertIn("15500–15750 구간 4% 반영", footer)
            self.assertIn("15750–16000 구간 96% 반영", footer)
            i.followup.send.assert_not_called()
            i.delete_original_response.assert_not_called()
            self.assertIn("신곡 14.0~14.6 · 구곡 14.2~14.8", result.header)
            self.assertIn("달성 제외", result.header)
            self.assertEqual(len(result.rows), 2)

    async def test_public_self_distribution(self):
        import bot
        data = dict(
            rating=15794, version=26, handle="example",
            best=dict(new=list(range(15)), old=list(range(15, 50))),
            records=[dict(chartId=k, rating=312) for k in range(50)],
        )
        index = SongLookup([dict(SONG, sheets=[dict(SHEET, chartId=51, era="old")])], [])
        with (
            patch.object(bot, "_song_lookup", index),
            patch("maishift.load", return_value={"handle": "example"}),
            patch("maishift.compatible_player", return_value=data) as get,
            patch("maishift.public", side_effect=[
                dict(band={"from": a, "to": b}, charts=[]) for a,b in [(15750,16000),(16000,16050)]
            ]),
        ):
            i = Mock(response=AsyncMock(), followup=AsyncMock(), edit_original_response=AsyncMock(), delete_original_response=AsyncMock())
            await bot.tree.get_command("달성률분포").callback(i)
            get.assert_called_once_with(i.user.id, None, "example")
            i.response.defer.assert_awaited_once_with(thinking=True, ephemeral=False)
            i.followup.send.assert_not_called()
            i.delete_original_response.assert_not_called()
            reply = i.edit_original_response.call_args.kwargs
            self.assertFalse(reply["view"].private)
            self.assertEqual(reply["attachments"][0].filename, "top15.png")
            self.assertIn("신곡 14.0~14.6 · 구곡 14.0~14.6", reply["view"].result.header)

    async def test_public_callbacks(self):
        with patch.dict(os.environ, DISCORD_TOKEN="test", BOT_DEVELOPER_ID="1"):
            import bot
        tree = bot.tree
        group = tree.get_command("마이시프트")
        for name in ("연동", "해제"):
            self.assertFalse(group.get_command(name).parameters)
        commands = [tree.get_command(n) for n in ("달성률분포", "레이팅계산", "딱코계산")]
        commands.append(group.get_command("기록"))
        i = Mock(response=AsyncMock(), followup=AsyncMock(), edit_original_response=AsyncMock(), delete_original_response=AsyncMock(), message=AsyncMock())
        i.user.id = 7
        song, _ = merged([SONG], [REMOTE])
        db.save_cache("songs", dict(region="intl", version=26, songs=[REMOTE]))
        with (
            patch.object(bot, "_song_lookup", SongLookup([song], [])),
            patch("maishift.request", side_effect=self.public_data()) as get,
            patch("maishift.player", side_effect=AssertionError),
        ):
            for cmd in commands:
                self.assertEqual([p.display_name for p in cmd.parameters[-2:]], ["유저", "핸들"])
            await commands[0].callback(i, user=Mock(id=1), handle="example")
            self.assertIn("하나만", i.response.send_message.call_args.args[0])
            await commands[0].callback(i, options=True, handle=api.BASE + "/profile/example")
            modal = i.response.send_modal.call_args.args[0]
            components = modal.to_dict()["components"]
            for item, val in zip(components, ["14.8~14.8", "15500", "15750", ["SSS"], ["all"]]):
                item["component"]["values" if isinstance(val, list) else "value"] = val
            modal._refresh(i, components, {})
            with patch(
                "maishift.public", return_value=dict(band={"from": 15500, "to": 15750}, charts=[])
            ):
                await modal.on_submit(i)
            reply = i.edit_original_response.call_args.kwargs
            i.response.defer.assert_awaited_with(thinking=True, ephemeral=False)
            i.delete_original_response.assert_not_called()
            self.assertEqual(reply["view"].uid, 7)
            self.assertEqual(reply["view"].result.handle, "example")
            self.assertEqual(reply["attachments"][0].filename, "top15.png")
            await reply["view"].full.callback(i)
            embed = i.response.edit_message.call_args.kwargs["embed"]
            self.assertIn("@example", embed.title)
            self.assertIn("☑", embed.fields[0].value)
            self.assertIn(f"[Title]({api.BASE}/songs/33)", embed.fields[0].value)
            await commands[1].callback(i, song="Title", handle="example")
            embed = i.edit_original_response.call_args.kwargs["embed"]
            self.assertIn("@example", embed.description)
            self.assertIn("B15 편입", embed.description)
            await commands[2].callback(i, 320, handle="example")
            reply = i.edit_original_response.call_args.kwargs
            self.assertEqual(reply["view"].session.plan.p.handle,"example")
            self.assertEqual(reply["view"].session.plan.final,320)
            self.assertEqual(reply["attachments"][0].filename,"route-1.png")
            await reply["view"].plus.callback(i)
            self.assertEqual(i.edit_original_response.call_args.kwargs["view"].ap_count, 1)
            await commands[3].callback(i, handle="example")
            reply = i.edit_original_response.call_args.kwargs
            i.response.defer.assert_awaited_with(thinking=True, ephemeral=False)
            i.delete_original_response.assert_not_called()
            self.assertIn("@example", reply["embed"].title)
            self.assertIn("Title", reply["attachments"][0].fp.read().decode("utf-8-sig"))
            self.assertEqual(get.call_count, 2)
            with patch("maishift.target_player", side_effect=ValueError(api.NO_PUBLIC)):
                await modal.on_submit(i)
                self.assertIn("비공개", i.followup.send.call_args.args[0])

    async def test_rating_commands(self):
        with patch.dict(os.environ, DISCORD_TOKEN="test", BOT_DEVELOPER_ID="1"):
            import bot
        import rating_ui

        index = SongLookup([SONG], [])
        self.assertEqual(rating_ui.choose(index, "Title", "", 13.1)[2], 141)
        with patch.object(bot, "_song_lookup", index):
            i = Mock(followup=AsyncMock(),delete_original_response=AsyncMock())
            i.user.id = 3
            i.response = AsyncMock()
            i.edit_original_response = AsyncMock()
            cmd = bot.tree.get_command("레이팅계산")
            self.assertTrue(cmd.parameters[0].autocomplete)
            await cmd.callback(i, constant=14.8)
            self.assertFalse(i.response.defer.call_args.kwargs["ephemeral"])
            view = i.edit_original_response.call_args.kwargs["view"]
            await view.next.callback(i)
            self.assertEqual(view.page, 1)
            exact = bot.tree.get_command("딱코계산")
            await exact.callback(i, 16000)
            self.assertIn("연동", i.followup.send.call_args.args[0])
            self.assertTrue(i.followup.send.call_args.kwargs["ephemeral"])
            db.save_cache("songs", dict(region="intl", version=26, songs=[REMOTE]))
            fixture = dict(version=26, rating=0, records=[], best=dict(new=[], old=[]))
            with patch("maishift.player", return_value=fixture) as get:
                await cmd.callback(i, constant=14.8)
                self.assertTrue(i.followup.send.call_args.kwargs["ephemeral"])
                self.assertIn("embed", i.followup.send.call_args.kwargs)
                get.reset_mock()
                await exact.callback(i, 333)
                get.assert_called_once()
                self.assertTrue(i.followup.send.call_args.kwargs["ephemeral"])
                private = i.followup.send.return_value.edit.call_args.kwargs
                self.assertTrue(private["view"].session.private)
                self.assertEqual(private["view"].session.plan.final,333)
            with (
                patch("maishift.load", return_value={"handle": "example"}),
                patch("maishift.public_player", return_value=dict(fixture, handle="example")),
                patch("maishift.player", side_effect=AssertionError),
            ):
                i.followup.send.reset_mock()
                i.delete_original_response.reset_mock()
                await cmd.callback(i, constant=14.8)
                i.response.defer.assert_called_with(thinking=True, ephemeral=False)
                self.assertIn("@example", i.edit_original_response.call_args.kwargs["embed"].description)
                i.followup.send.assert_not_called()
                i.delete_original_response.assert_not_called()
                await exact.callback(i, 333)
                reply = i.edit_original_response.call_args.kwargs
                i.response.defer.assert_called_with(thinking=True, ephemeral=False)
                i.followup.send.assert_not_called()
                i.delete_original_response.assert_not_called()
                self.assertEqual(reply["view"].session.plan.p.handle, "example")
            await bot.randsong.callback(i, True)
            self.assertIsInstance(i.response.send_modal.call_args.args[0], SongModal)

    async def test_icons_and_links(self):
        import bot

        for kind, icon in [("dx", bot.DX_ICON), ("std", bot.STD_ICON)]:
            with patch.object(bot, "_emoji_ids", None):
                self.assertIn(icon, bot.make_song_embed(SONG, dict(SHEET, type=kind), None).title)
            with patch.object(bot, "_emoji_ids", set()):
                self.assertEqual(bot.get_type_icon(kind), "DX" if kind == "dx" else "ST")
        sheet = dict(
            SHEET,
            notesUrl="https://mai-notes.com/",
            external="https://www.youtube.com/results?search_query=test",
        )
        args = dict(user_id=1, current_chart=SONG, current_p1_sheet=sheet, current_p2_sheet=None)
        for view in [bot.SongResultView(**args), bot.RandomSongResultView(results=[SONG], **args)]:
            links = {b.label: b.url for b in view.children if b.url}
            self.assertEqual(links, {"채보영상": sheet["external"]})

    async def test_alias_dm_shared_song_and_restart(self):
        import bot

        song = dict(SONG, title="Test Title", sheets=[SHEET, dict(SHEET, type="std")])
        with patch("maimai_db.get_data", return_value=([song], 0)):
            db.refresh()
        db.alias_change("a", "첫별명", 11)
        second, _, _ = db.alias_change("a", "둘째별명", 12)
        index = db.index()
        self.assertEqual(len(index.autocomplete("첫별명")), 2)
        channel = Mock(spec=bot.discord.DMChannel, send=AsyncMock())
        msg = Mock(channel=channel, guild=None, content="m!곡별명 Test Title")
        msg.author.bot = False
        msg.author.create_dm = AsyncMock(return_value=channel)
        msg.author.id = bot.BOT_DEVELOPER_ID + 1
        await bot.on_message(msg)
        channel.send.assert_not_called()
        msg.author.id = bot.BOT_DEVELOPER_ID
        with patch.object(bot, "_song_lookup", index):
            await bot.on_message(msg)
            page = channel.send.call_args.kwargs
            self.assertEqual(page["embed"].fields[1].value, "첫별명")
            self.assertTrue(page["view"].prev.disabled)
            i = Mock(guild=None, response=AsyncMock(), edit_original_response=AsyncMock())
            i.user.id = bot.BOT_DEVELOPER_ID
            await page["view"].next.callback(i)
            page = i.response.edit_message.call_args.kwargs
            self.assertEqual(page["embed"].fields[1].value, "둘째별명")
            restarted = bot.AliasAdmin(second, browse=True)
            self.assertTrue(restarted.is_persistent())
            self.assertEqual(restarted.remove.custom_id, page["view"].remove.custom_id)
            await restarted.remove.callback(i)
            self.assertEqual(i.edit_original_response.call_args.kwargs["embed"].footer.text, "1 / 1")
            self.assertFalse(bot._song_lookup.autocomplete("둘째별명"))
            msg.content = "m!곡별명 [ST] 첫별명"
            await bot.on_message(msg)
            self.assertEqual(channel.send.call_args.kwargs["embed"].fields[1].value, "첫별명")

    async def test_admin_refresh(self):
        with patch.dict(os.environ, DISCORD_TOKEN="test", BOT_DEVELOPER_ID="1"):
            import bot
        self.assertIsNone(bot.tree.get_command("곡db갱신"))
        self.assertTrue(bot.client.intents.dm_messages)
        channel = Mock(spec=bot.discord.DMChannel)
        progress = Mock(edit=AsyncMock())
        channel.send = AsyncMock(return_value=progress)
        i = Mock(channel=channel, guild=None, content="m!곡갱신")
        i.author.bot = False
        i.author.id = bot.BOT_DEVELOPER_ID + 1
        i.author.create_dm = AsyncMock(return_value=channel)
        with patch("maimai_db.refresh") as run:
            await bot.on_message(i)
            i.author.create_dm.assert_not_awaited()
            i.author.id = bot.BOT_DEVELOPER_ID
            for key, value in (
                ("author", Mock(id=bot.BOT_DEVELOPER_ID, bot=True)),
                ("guild", Mock()),
                ("channel", Mock(spec=bot.discord.GroupChannel)),
                ("channel", Mock(spec=bot.discord.DMChannel, id=43)),
                ("content", "m!곡갱신 extra"),
                ("content", "m!곡db갱신"),
                ("content", "m!곡검색"),
            ):
                with patch.object(i, key, value):
                    await bot.on_message(i)
            run.assert_not_called()
            channel.send.assert_not_awaited()
        db.refresh()
        db.alias_change("a", "별명테스트", 11)
        manifest = Mock()
        manifest.json.return_value = {
            "songs": {"k": {"type": "deluxe", "title": "Title", "artist": "Artist"}},
            "charts": [{"has_chart_data": False}],
        }
        remote = dict(region="intl", version=26, songs=[REMOTE])
        with (
            patch.object(bot, "_song_lookup", None),
            patch("maimai_db.requests.get", return_value=manifest),
            patch.dict(os.environ, MAISHIFT_API_KEY="test"),
            patch("maishift.request", return_value=remote) as request,
        ):
            await bot.on_message(i)
            channel.send.assert_awaited_once()
            request.assert_called_once_with("v1/songs?region=intl", 10)
            embed = progress.edit.call_args.kwargs["embed"]
            values = {f.name: f.value for f in embed.fields}
            self.assertEqual(values["마이시프트 매핑"], "1개")
            self.assertEqual(values["수정된 곡 정보"], "1곡")
            self.assertTrue(bot._song_lookup.autocomplete("곡제목"))
            self.assertTrue(bot._song_lookup.autocomplete("별명테스트"))
            with db.connect() as conn:
                conn.execute("UPDATE sheets SET data=json_set(data, '$.source', 'estimated')")
            self.assertEqual(db.refresh(force=True, report=True)["modified"], 0)
            with closing(sqlite3.connect(str(db.DB) + ".lock")) as lock:
                lock.execute("BEGIN IMMEDIATE")
                await bot.on_message(i)
                self.assertIn("사용 중", progress.edit.call_args.kwargs["content"])
            with patch("maishift.request", side_effect=api.Unavailable("private")):
                await bot.on_message(i)
                content = progress.edit.call_args.kwargs["content"]
                self.assertIn("실패", content)
                self.assertNotIn("private", content)
            with (
                patch("maimai_db.get_data", return_value=([SONG, SONG], 0)),
                patch("maishift.request", return_value=dict(remote, version=27)),
            ):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.refresh(force=True, report=True)
            self.assertEqual(db.cache("songs")[1]["version"], 26)
            self.assertTrue(db.index().autocomplete("곡제목"))

    def test_modified_and_added_are_distinct(self):
        second = dict(SONG, songId="b")
        before = [SONG, second, dict(SONG, songId="c")]
        with patch("maimai_db.get_data", return_value=(before, 0)):
            db.refresh()
        after = [
            dict(
                SONG,
                title="changed",
                sheets=[dict(SHEET, internalLevelValue=14.3), dict(SHEET, difficulty="expert")],
            ),
            dict(second, sheets=[dict(SHEET, type="std")]),
            dict(SONG, songId="d"),
        ]
        with patch("maimai_db.get_data", return_value=(after, 0)):
            report = db.refresh(report=True)
            self.assertEqual((report["old_songs"], report["songs"], report["added_songs"]), (3, 3, 1))
            self.assertEqual((report["old_sheets"], report["sheets"], report["added_sheets"]), (3, 4, 3))
            self.assertEqual(report["modified"], 2)
            self.assertEqual(db.refresh(report=True)["modified"], 0)

    async def test_constant_source_does_not_change_labels(self):
        with patch.dict(os.environ, DISCORD_TOKEN="test", BOT_DEVELOPER_ID="1"):
            import bot
        import rating_ui

        for source in ("estimated", "maishift"):
            sheet = dict(SHEET, source=source)
            song = dict(SONG, sheets=[sheet])
            self.assertEqual(stats.chart_label(sheet), "DX MASTER 14.1")
            embed = bot.make_song_embed(song, sheet, None)
            self.assertNotIn("14.1?", str(embed.to_dict()))
            page = rating_ui.rating_pages(141, song, sheet)[0]
            self.assertNotIn("추정", str(page.to_dict()))

    async def test_filtered_draw_preserves_public_response(self):
        with patch.dict(os.environ, DISCORD_TOKEN="test", BOT_DEVELOPER_ID="1"):
            import bot
        i = Mock(edit_original_response=AsyncMock(), delete_original_response=AsyncMock())
        i.user.id = 1
        i.response.defer = AsyncMock()
        i.followup.send = AsyncMock()
        with patch.object(bot, "_song_lookup", SongLookup([SONG], [])):
            view = SongFilterView(1, bot.draw_song)
            await view.submit.callback(i)
            i.response.defer.assert_awaited_once_with(thinking=False)
            i.edit_original_response.assert_awaited_once()
            self.assertIn("Title", i.edit_original_response.call_args.kwargs["embed"].title)
            i.followup.send.assert_not_called()
            i.delete_original_response.assert_not_called()
            with patch.object(bot, "search_chart", return_value=[]):
                await bot.randsong.callback(i)
            self.assertTrue(i.followup.send.call_args.kwargs["ephemeral"])

    async def test_notification_commands_and_restart(self):
        with patch.dict(os.environ, DISCORD_TOKEN="test", BOT_DEVELOPER_ID="1"):
            import bot
        with (
            patch("bot.deployment", return_value=("abcdef", "abc test")),
            patch.object(bot.client, "get_user", return_value=AsyncMock()) as user,
        ):
            await bot.notify_developer_update()
            db.migrate()
            await bot.notify_developer_update()
            user.return_value.send.assert_awaited_once()
        index = SongLookup([SONG], [])
        i = Mock()
        i.user.id = 1
        i.delete_original_response = AsyncMock()
        i.response.defer = AsyncMock()
        i.edit_original_response = AsyncMock()
        i.followup.send = AsyncMock()
        with patch.object(bot, "_song_lookup", index):
            await bot.randsong.callback(i)
            i.response.defer.assert_awaited_once_with(thinking=True, ephemeral=False)
            self.assertIn("Title", i.edit_original_response.call_args.kwargs["embed"].title)
            i.followup.send.assert_not_called()
            i.delete_original_response.assert_not_called()
            cmd = bot.tree.get_command("달성률분포")
            self.assertFalse(cmd.parameters[0].default)
            self.assertFalse(bot.randsong.parameters[0].default)
            await cmd.callback(i, False)
            self.assertIn("연동", i.followup.send.call_args.args[0])
        self.assertTrue(bot.AliasAdmin(3).is_persistent())
        self.assertEqual(
            bot.make_song_embed(SONG, dict(SHEET, chartId=33), None).url, api.BASE + "/songs/33"
        )


class Statistics(unittest.IsolatedAsyncioTestCase):
    def test_b35_and_b15(self):
        data = dict(
            rating=15740,
            best=dict(new=list(range(15)), old=list(range(15, 50))),
            records=[
                dict(chartId=i, ratingAccurate=False, rating=312 if i < 15 else 318) for i in range(50)
            ],
        )
        self.assertEqual(
            stats.filters(data), ({"new": (140, 146), "old": (142, 148)}, 15740, 15990, "SSS+")
        )
        data["best"]["old"].pop()
        with self.assertRaises(ValueError):
            stats.filters(data)
        self.assertEqual(stats.filters(data, era="new")[0], {"new": (140, 146)})
        self.assertEqual(stats.filters(None, "13.9~14.2", "15740", "15990")[0]["old"], (139, 142))
        for bad in ("14.11~15.0", "15.0~13.0"):
            with self.assertRaises(ValueError):
                stats.filters(data, bad)

    def test_bands_counts_and_linear_integral(self):
        self.assertEqual(stats.bands(15750, 16000), ([(15750, 16000)], ""))
        self.assertEqual(stats.bands(15770, 15900), ([(15750, 16000)], stats.SINGLE))
        self.assertEqual(stats.bands(16010, 16040), ([(16000, 16050)], stats.SINGLE))
        self.assertEqual(stats.bands(15740, 15990)[1], stats.APPROX)
        with self.assertRaises(ValueError):
            stats.bands(12000, 14000)
        pair = [(13500, 14000), (14000, 14250)]
        self.assertEqual(stats.percent(pair, [(0, 100), (300, 0)], 13500, 14250), 75)
        self.assertIsNone(stats.percent(pair, [None, (300, 0)], 13500, 14250))
        self.assertEqual(stats.percent(pair, [(0, 100), (0, 300)], 13700, 14100), 0)
        self.assertEqual(stats.percent(pair, [(100, 0), (300, 0)], 13700, 14100), 100)
        self.assertEqual(stats.percent(pair[:1], [(45, 55)], 13700, 13900), 45)
        # Densities of hits 0.2 and 0.4, misses constant 0.2 across unequal widths.
        self.assertAlmostEqual(
            stats.percent(pair, [(100, 100), (100, 50)], 13750, 14250),
            100 * (100 + 250 * 4 / 15) / (250 + 250 / 15),
        )
        self.assertIsNone(stats.counts(dict(players=4, suppressed=True), "SSS+"))
        self.assertEqual(
            stats.counts(dict(players=12, suppressed=False, counts=dict.fromkeys(stats.LOWER, 1)), "SSS+"),
            (5, 7),
        )

    def test_sample_and_mean(self):
        value, n, estimated = stats.estimate(
            [(15500, 15750), (15750, 16000)], [(5, 5), (10, 30)], 15740, 15990
        )
        self.assertEqual(n, 50)
        self.assertNotEqual(n, estimated)
        self.assertTrue(0 < value < 100)
        self.assertIsNone(stats.estimate([(15500, 15750), (15750, 16000)], [(5, 5), None], 15740, 15990))
        rows = [(SONG, SHEET, x, False, n, n) for x, n in [(0, 100), (100, 5), (None, None)]]
        result = stats.Result("", "", rows)
        self.assertEqual(result.average, 50)
        self.assertIn("50.00%", ui.distribution_embed(result, 0).footer.text)
        with Image.open(BytesIO(art.list_page(result, 0)[0])) as image:
            self.assertEqual(image.getpixel((1100, 265)), ImageColor.getrgb(art.MEAN))

    async def test_top_image_uses_full_mean_and_starts_at_first(self):
        rows = [
            (dict(SONG, title=f"곡{k}"), SHEET, 100 if k < 15 else 0, k == 0, 100, 100) for k in range(20)
        ]
        result = stats.Result("header", "", rows, "test")
        view = ui.Pages(result, 1)
        view.page = 1
        self.assertEqual([b.label for b in view.children], ["전체 보기"])
        i = Mock(response=AsyncMock(), followup=AsyncMock(), filesize_limit=8000000, edit_original_response=AsyncMock(), delete_original_response=AsyncMock())
        with patch.object(art, "text", wraps=art.text) as draw:
            await view.top.callback(i)
        strings = [call.args[3] for call in draw.call_args_list]
        self.assertIn("달성률 분포 · 상위 15개", strings)
        self.assertIn("곡0", strings)
        self.assertIn("곡14", strings)
        self.assertNotIn("곡15", strings)
        self.assertIn("@test", strings)
        i.delete_original_response.assert_not_called()
        files = i.edit_original_response.call_args.kwargs["attachments"]
        self.assertEqual(len(files), 1)
        with Image.open(files[0].fp) as im:
            self.assertEqual(im.getpixel((768 + 498, 265)), ImageColor.getrgb(art.MEAN))
        self.assertEqual(art.list_page(stats.Result("x", "", rows[:4]), 0, top15=True)[1], 4)
        self.assertEqual(art.list_page(result, 14, top15=True)[1], 1)
        await view.full.callback(i)
        i.delete_original_response.assert_not_called()
        full = i.response.edit_message.call_args.kwargs
        self.assertEqual(full["attachments"], [])
        self.assertIn("곡10", full["embed"].fields[0].value)
        self.assertEqual([b.label for b in view.children], ["이전 페이지", "다음 페이지", "상위 15개 이미지"])
        with patch.object(art, "list_page", side_effect=AssertionError):
            await view.top.callback(i)
            self.assertIsNone(i.edit_original_response.call_args.kwargs["embed"])
            await view.full.callback(i)
        self.assertEqual(view.page, 1)
        i.followup.send.assert_not_called()

    async def test_checked_rows_and_paging(self):
        charts = [dict(SONG, title=str(i), sheets=[dict(SHEET, chartId=i)]) for i in range(19)]
        payload = dict(
            band={"from": 15750, "to": 16000},
            charts=[
                dict(
                    chartId=i,
                    players=100,
                    suppressed=False,
                    counts=dict.fromkeys(stats.LOWER, 0) | {"SSS": i},
                )
                for i in range(18)
            ],
        )
        with patch("maishift.public", return_value=payload):
            result = stats.query(
                charts,
                dict(records=[dict(chartId=0, achievement=1005000)]),
                stats.filters(None, "14.1~14.1", "15760", "15990", era="new"),
            )
        self.assertIsNone(result.rows[-1][2])
        view = ui.Pages(result, 1)
        self.assertIn("☑", view.embed().fields[0].value)
        self.assertIn("적용 레이팅", view.embed().description)
        self.assertEqual(result.source, "maishift 데이터")
        self.assertEqual(len(view.embed().fields), 10)
        i = Mock()
        i.response.edit_message = AsyncMock()
        await view.next.callback(i)
        self.assertEqual(len(view.embed().fields), 9)
        self.assertNotIn("n=", view.embed().fields[-1].value)
        await view.prev.callback(i)
        self.assertEqual(view.page, 0)
        self.assertFalse(stats.achieved(None, "SSS+"))
        self.assertTrue(stats.achieved(dict(combo="ALL_PERFECT_PLUS"), "AP"))
        self.assertEqual(art.list_page(result, 0)[1], 19)
        self.assertEqual(art.list_page(result, 18)[1], 1)


class Rendering(unittest.TestCase):
    def test_frames_zero_hatching_and_titles(self):
        self.assertEqual(art.FRAMES, (0, 1, 2, 3, 4, 5, 6, 9))
        self.assertEqual(art.EDGES[7] - art.EDGES[6], 3 * (art.EDGES[2] - art.EDGES[1]))
        for missing in (None, "touch", "break", "tap", "hold", "slide"):
            counts = SHEET["noteCounts"].copy()
            if missing:
                counts[missing] = 0
            raw = art.note_image(dict(SONG, title="긴 제목 曲名 ★" * 35), dict(SHEET, noteCounts=counts))
            with Image.open(BytesIO(raw)) as im:
                for x in art.EDGES:
                    self.assertEqual(im.getpixel((x, 792)), ImageColor.getrgb(art.LINE))
                if missing:
                    y = 442 + list(counts).index(missing) * 88
                    xs = [
                        x
                        for x in range(214, 350)
                        if im.getpixel((x, y + 27)) == ImageColor.getrgb("#91858d")
                    ]
                    self.assertTrue(2 <= len(xs) <= 8)
                    self.assertEqual(max(xs) - min(xs) + 1, len(xs))

    def test_center_crop_geometry(self):
        original = Image.new("RGB", (320, 180))
        ImageDraw.Draw(original).rectangle((140, 70, 179, 109), "white")
        for w, h in [(164, 228), (169, 110), (450, 180), (320, 360)]:
            with patch("maimai_theme.Image.open", return_value=original.copy()):
                output = art.canvas(w, h)
            x, y, r, b = output.convert("L").point(lambda n: 255 if n >= 128 else 0).getbbox()
            self.assertAlmostEqual(x + r, w, delta=1)
            self.assertAlmostEqual(y + b, h, delta=1)
            self.assertAlmostEqual(r - x, b - y, delta=1)
            self.assertAlmostEqual(r - x, 40 * max(w / 320, h / 180), delta=1)

    def test_loss_cell_geometry(self):
        from fractions import Fraction

        for width in (429, 399, 143):
            im = Image.new("RGB", (width + 40, 110))
            draw = ImageDraw.Draw(im)
            with patch.object(draw, "text", wraps=draw.text) as calls:
                art.loss_cell(draw, 20, width + 20, 10, Fraction(1, 75), Fraction(1, 15))
            primary, secondary = calls.call_args_list

            def bounds(call):
                return draw.textbbox(*call.args, font=call.kwargs["font"], anchor=call.kwargs.get("anchor"))

            main, sub = bounds(primary), bounds(secondary)
            self.assertGreater(min(main[0], sub[0]), 20)
            self.assertLess(max(main[2], sub[2]), 20 + width)
            self.assertEqual(secondary.kwargs["font"].size, 17)
            if width >= 399:
                self.assertGreater((main[0] + sub[2]) / 2, 20 + width / 2)
                with patch.object(draw, "text", wraps=draw.text) as other:
                    art.loss_cell(draw, 20, width + 20, 10, Fraction(1, 75), Fraction(1, 1500))
                self.assertEqual(other.call_args_list[0].args[0], primary.args[0])
                self.assertEqual(sub[0] - main[2], 10)
                self.assertGreater(sub[3], main[3])
                self.assertGreater(primary.kwargs["font"].size, 26)
            else:
                self.assertLess(main[3], sub[1])

    def test_miss_and_rounded_mask(self):
        self.assertEqual(art.EDGES[:-1], [210, 353, 496, 639, 782, 925, 1068, 1497])
        edge = art.EDGES[-1]
        self.assertGreater(edge - 1497, 350)
        counts = dict(SHEET["noteCounts"], **{"break": 0})
        with Image.open(BytesIO(art.note_image(SONG, dict(SHEET, noteCounts=counts)))) as image:
            bg = art.canvas(*image.size)
            for x, y in [(edge, 866), (edge - 2, 864), (edge + 1, 800), (30, 866), (edge, 303)]:
                self.assertEqual(image.getpixel((x, y)), bg.getpixel((x, y)))
            self.assertNotEqual(image.getpixel((edge - 16, 850)), bg.getpixel((edge - 16, 850)))
