import asyncio
import logging
import os
import subprocess
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from io import BytesIO
import time
from urllib.parse import quote

import discord
import requests
from discord import app_commands
from dotenv import load_dotenv

from thumbnail_board import build_gameplaza_thumbnail_board
from youtube_live import (
    MachineStatus,
    YouTubeLiveError,
    get_gameplaza_machine_statuses,
)
from song_search import search_chart, choose_chart
import maimai_db as db
import maimai_image as art
import maishift
import interactions as ui
import maimai_ui
import rating_ui
from song_presentation import format_song_constants
from song_filter import SongFilterView, SongModal

load_dotenv(".env")

TOKEN = os.getenv("DISCORD_TOKEN")
BOT_DEVELOPER_ID = os.getenv("BOT_DEVELOPER_ID")
GAMEPLAZA_YOUTUBE_URL = os.getenv(
    "GAMEPLAZA_YOUTUBE_URL",
    "https://www.youtube.com/@GAMEPLAZA_C/streams",
)

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is not set in .env")
if not BOT_DEVELOPER_ID:
    raise RuntimeError("BOT_DEVELOPER_ID is not set in .env")

BOT_DEVELOPER_ID = int(BOT_DEVELOPER_ID)


intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)
_synced = False
_song_lookup = None
_song_lookup_task = None


_index_lock = asyncio.Lock()


async def refresh_song_lookup():
    global _song_lookup
    async with _index_lock:
        index = await asyncio.to_thread(db.index)
        if index:
            _song_lookup = index


def refresh_embed(result, elapsed):
    embed = discord.Embed(title="곡 DB 갱신 완료", color=0xFA957E)
    embed.add_field(name="곡", value=f"{result['old_songs']:,} → {result['songs']:,}")
    embed.add_field(name="채보", value=f"{result['old_sheets']:,} → {result['sheets']:,}")
    embed.add_field(name="마이시프트 매핑", value=f"{result['mapped']:,}개")
    embed.add_field(name="추가된 곡", value=f"{result['added_songs']:,}개")
    embed.add_field(name="추가된 채보", value=f"{result['added_sheets']:,}개")
    embed.add_field(name="수정된 곡 정보", value=f"{result['modified']:,}곡")
    source = "arcade-songs / maishift" if result["mapped"] else "arcade-songs"
    embed.set_footer(text=f"{source}  ·  소요 시간 {elapsed:.1f}초")
    return embed


@client.event
async def on_message(message: discord.Message):
    if (
        message.author.id != BOT_DEVELOPER_ID
        or message.author.bot
        or message.guild is not None
        or not isinstance(message.channel, discord.DMChannel)
    ):
        return
    parts = message.content.split(maxsplit=1)
    if not parts or (parts != ["m!곡갱신"] and parts[0] != "m!곡별명"):
        return
    # discord.py can synthesize a DMChannel for a guild-less message without recipients.
    dm = await message.author.create_dm()
    if dm.id != message.channel.id:
        return
    if parts[0] == "m!곡별명":
        if len(parts) == 1:
            return await dm.send("사용법: m!곡별명 곡제목")
        index = _song_lookup
        if not index:
            return await dm.send("곡 데이터를 준비 중입니다.")
        try:
            selection = index.resolve_selection(parts[1], song_only=True)
        except ValueError as exc:
            return await dm.send(str(exc))
        song, _ = index.selections[selection]
        rows = await asyncio.to_thread(alias_rows, song["songId"])
        if not rows:
            return await dm.send("이 곡에 등록된 별명이 없습니다.")
        return await dm.send(**alias_page(rows, 0), allowed_mentions=discord.AllowedMentions.none())
    progress = await dm.send("곡 DB를 갱신하고 있습니다…")
    started = time.monotonic()
    try:
        result = await asyncio.to_thread(db.refresh, force=True, report=True)
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return await progress.edit(
                content="곡 DB가 갱신 중이거나 사용 중입니다. 잠시 후 다시 시도하세요."
            )
        reason = "SQLite 파일과 저장 공간을 확인하세요."
    except maishift.Unavailable as exc:
        reason = exc.catalogue_message()
    except requests.RequestException:
        reason = "곡 데이터 서버에 연결하지 못했습니다."
    except (KeyError, TypeError, ValueError):
        reason = "곡 데이터가 불완전하거나 API 설정이 올바르지 않습니다."
    except Exception as exc:
        logging.warning("수동 곡 갱신 실패 (%s)", type(exc).__name__)
        reason = "DB 저장 또는 백업에 실패했습니다."
    else:
        try:
            await refresh_song_lookup()
        except Exception as exc:
            logging.warning("검색 목록 반영 실패 (%s)", type(exc).__name__)
            return await progress.edit(
                content="DB 갱신은 완료했지만 검색 목록 반영에 실패했습니다. 자동으로 다시 시도합니다."
            )
        elapsed = time.monotonic() - started
        logging.info("수동 곡 갱신 완료 · %d곡 · %.1f초", result["songs"], elapsed)
        return await progress.edit(content=None, embed=refresh_embed(result, elapsed))
    logging.warning("수동 곡 갱신 실패 · %s", reason)
    await progress.edit(content=f"곡 DB 갱신 실패 · {reason} 기존 곡 목록을 유지했습니다.")


async def keep_song_lookup_updated():
    seen = None
    cleanup = 0
    next_attempt = 0
    interval = max(300, int(os.getenv("MAIMAI_REFRESH", 21600)))
    while not client.is_closed():
        maishift.expire_profiles()
        if maishift.configured() and time.monotonic() >= cleanup:
            cleanup = time.monotonic() + 3600
            try:
                await asyncio.to_thread(maishift.expire_records)
            except Exception as exc:
                logging.warning("개인 기록 정리 실패 (%s)", type(exc).__name__)
        try:
            with db.connect() as conn:
                row = conn.execute("SELECT value FROM state WHERE key='updated'").fetchone()
            stamp = float(row[0]) if row else 0
            if time.time() - stamp >= interval and time.monotonic() >= next_attempt:
                count, issues = await asyncio.to_thread(db.refresh)
                logging.info("정기 곡 갱신 완료 · %d곡 · 매핑 확인 대상 %d건", count, issues)
                with db.connect() as conn:
                    stamp = float(conn.execute("SELECT value FROM state WHERE key='updated'").fetchone()[0])
                await refresh_song_lookup()
            elif seen != stamp:
                await refresh_song_lookup()
            seen = stamp
        except maishift.Unavailable as exc:
            next_attempt = time.monotonic() + interval
            logging.warning("정기 곡 갱신 실패 · %s 기존 목록 유지", exc.catalogue_message())
        except Exception as e:
            logging.warning("곡 갱신 실패 (%s), 기존 목록 유지", type(e).__name__)
            await asyncio.sleep(240 if _song_lookup else 0)
        await asyncio.sleep(60)



SONG_PAGE_BASE_URL = (
    "https://arcade-songs.zetaraku.dev/"
    "maimai/song/?id="
)

WORD_JOINER = "\u2060"


# ---------------------------------------------------------
# 난이도 이름 / 임베드 색
# ---------------------------------------------------------

DIFFICULTY_INFO = {
    "basic": {
        "name": "BASIC",
        "color": 0x22BB5B,
    },
    "advanced": {
        "name": "ADVANCED",
        "color": 0xFB9C2D,
    },
    "expert": {
        "name": "EXPERT",
        "color": 0xF64861,
    },
    "master": {
        "name": "MASTER",
        "color": 0x9E45E2,
    },
    "remaster": {
        "name": "Re:MASTER",
        "color": 0xBA67F8,
    },
}


# ---------------------------------------------------------
# DX / STD 아이콘
# WORD JOINER를 사이에 넣어서 중간 줄바꿈 방지
# ---------------------------------------------------------

DX_EMOJIS = [
    "<:dx1:1546757257478410260>",
    "<:dx2:1546757259025977384>",
    "<:dx3:1546757260594778173>",
    "<:dx4:1546757261999738921>",
]

STD_EMOJIS = [
    "<:st1:1547465912507048027>",
    "<:st2:1547465914113466438>",
    "<:st3:1547465915581337630>",
    "<:st4:1547465916982231050>",
]

DX_ICON = WORD_JOINER.join(DX_EMOJIS)
STD_ICON = WORD_JOINER.join(STD_EMOJIS)


# ---------------------------------------------------------
# False Amber 전용 아이콘
# ---------------------------------------------------------

FALSE_AMBER_EMOJIS = [
    "<a:falseamber1:1547465948909404271>",
    "<a:falseamber2:1547465951341969428>",
    "<a:falseamber3:1547465954147958784>",
    # "<a:falseamber4:1547465956098580530>",
    # "<a:falseamber5:1547465957809586176>",
    # "<a:falseamber6:1547465959600820224>",
]

# 괄호 시작부터 끝까지 줄바꿈 방지
FALSE_AMBER_GROUP = WORD_JOINER.join(
    [
        "(",
        *FALSE_AMBER_EMOJIS,
        ")",
    ]
)


# =========================================================
# 제목 표시용
# =========================================================

def get_display_title(song_title: str) -> str:
    """
    False Amber로 시작하는 긴 제목은
    전용 표시 이름으로 교체.
    """

    if song_title.startswith("False Amber"):
        return (
            f"False Amber "
            f"{FALSE_AMBER_GROUP}"
        )

    return song_title


# =========================================================
# DX / STD 표시
# =========================================================

_emoji_ids = None


def get_type_icon(sheet_type: str) -> str:
    parts = DX_EMOJIS if sheet_type == "dx" else STD_EMOJIS
    if (
        sheet_type in ("dx", "std")
        and _emoji_ids is not None
        and not all(int(x.split(":")[-1][:-1]) in _emoji_ids for x in parts)
    ):
        return "DX" if sheet_type == "dx" else "ST"

    if sheet_type == "dx":
        return DX_ICON

    if sheet_type == "std":
        return STD_ICON

    # UTAGE 등 기타 타입
    return sheet_type.upper()


# =========================================================
# 채보 표시 문자열
# =========================================================

def format_chart(sheet: dict) -> str:

    difficulty_key = sheet["difficulty"]

    difficulty_name = (
        DIFFICULTY_INFO
        .get(
            difficulty_key,
            {
                "name": difficulty_key.upper()
            }
        )
        ["name"]
    )

    internal_level = sheet.get(
        "internalLevelValue"
    )

    if internal_level is None:
        return difficulty_name

    return f"{difficulty_name} {internal_level:.1f}"


# =========================================================
# 임베드 생성
# =========================================================

def make_song_embed(
    chart: dict,
    p1_sheet: dict,
    p2_sheet: dict | None,
) -> discord.Embed:

    # -----------------------------------------------------
    # 원래 곡 제목
    # URL 생성에는 이 값을 그대로 사용
    # -----------------------------------------------------

    original_title = chart["title"]

    # -----------------------------------------------------
    # Discord 표시용 제목
    # False Amber만 특수 처리
    # -----------------------------------------------------

    display_title = get_display_title(
        original_title
    )

    # -----------------------------------------------------
    # DX / STD 아이콘
    # -----------------------------------------------------

    song_type = get_type_icon(
        p1_sheet["type"]
    )

    # -----------------------------------------------------
    # 아티스트
    # -----------------------------------------------------

    song_artist = chart["artist"]

    # -----------------------------------------------------
    # 곡 상세 링크
    # -----------------------------------------------------

    song_link = (
        SONG_PAGE_BASE_URL
        + quote(
            chart.get("songId",original_title),
            safe=""
        )
    )

    # -----------------------------------------------------
    # 재킷
    # base URL + JSON imageName
    # -----------------------------------------------------

    if p1_sheet.get("chartId"):
        song_link = f"{maishift.BASE}/songs/{p1_sheet['chartId']}"
    song_cover = art.cover_url(chart.get("imageName"))

    # -----------------------------------------------------
    # 임베드 색
    # 1P로 선택된 채보 난이도 기준
    # -----------------------------------------------------

    difficulty_key = (
        p1_sheet["difficulty"]
    )

    embed_color = (
        DIFFICULTY_INFO
        .get(
            difficulty_key,
            {
                # UTAGE 등 색이 지정되지 않은 타입 fallback
                "color": 0x9E45E2
            }
        )
        ["color"]
    )

    # -----------------------------------------------------
    # 채보 표시
    # -----------------------------------------------------

    if p2_sheet is not None:

        chart_1p = (
            f"[1P] "
            f"{format_chart(p1_sheet)}"
        )

        chart_2p = (
            f"[2P] "
            f"{format_chart(p2_sheet)}"
        )

    else:

        chart_1p = format_chart(
            p1_sheet
        )

        # Discord Embed field value는
        # 완전한 빈 문자열 대신 zero-width space 사용
        chart_2p = "\u200b"

    # -----------------------------------------------------
    # Embed
    # -----------------------------------------------------

    if len(display_title) + len(song_type) > 255:
        display_title = display_title[:254 - len(song_type)] + "…"
    embed = discord.Embed(
        title=f"{display_title} {song_type}",
        description=song_artist,
        url=song_link,
        color=embed_color,
    )

    if song_cover:
        embed.set_thumbnail(url=song_cover)
    constants = format_song_constants(chart, p1_sheet["type"])
    value = "\n".join(line for line in (chart_2p.strip("\u200b"), constants) if line)
    embed.add_field(name=chart_1p[:256], value=value[:1024] or "\u200b", inline=False)
    aliases = [p1_sheet.get("ko"), *chart.get("aliases", []), *chart.get("file_aliases", [])]
    names = {}
    for name in aliases:
        if name and name.strip():
            names.setdefault(db.normalize(name), name.strip())
    if names:
        embed.set_footer(text=" · ".join(names.values())[:2048])
    return embed


# =========================================================
# 현재 선택 식별
# 다시 뽑기에서 직전 결과 반복 방지용
# =========================================================

def get_selection_key(
    chart: dict,
    p1_sheet: dict,
    p2_sheet: dict | None,
):

    p1_key = (
        p1_sheet.get("type"),
        p1_sheet.get("difficulty"),
        p1_sheet.get("internalLevelValue"),
    )

    if p2_sheet is not None:

        p2_key = (
            p2_sheet.get("type"),
            p2_sheet.get("difficulty"),
            p2_sheet.get("internalLevelValue"),
        )

    else:
        p2_key = None

    return (
        chart["title"],
        p1_key,
        p2_key,
    )


# =========================================================
# 결과 버튼 View
# =========================================================

def alias_embed(title, name, author, stamp):
    embed = discord.Embed(title="곡 별명 등록", color=0x59DCC6)
    for label, value in [
        ("곡 제목", title),
        ("등록 별명", discord.utils.escape_markdown(name)),
        ("등록자", f"<@{author}>"),
        ("등록 시각", datetime.fromtimestamp(stamp, ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M KST")),
    ]:
        embed.add_field(name=label, value=value, inline=False)
    return embed


class AliasModal(ui.Modal):
    def __init__(self, song=None, alias_id=None):
        super().__init__(title="별명 수정" if alias_id else "별명 추가", timeout=300)
        self.song = song
        self.alias_id = alias_id
        self.name = discord.ui.TextInput(max_length=40, placeholder="검색에 사용할 별명")
        self.add_item(discord.ui.Label(text="별명", component=self.name))

    async def on_submit(self, i):
        if self.alias_id and i.user.id != BOT_DEVELOPER_ID:
            return await i.response.send_message("관리자 전용입니다.", ephemeral=True)
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            key, name, stamp = await asyncio.to_thread(
                db.alias_change,
                self.song and self.song["songId"],
                self.name.value,
                i.user.id,
                self.alias_id,
            )
            await refresh_song_lookup()
        except ValueError as e:
            return await i.followup.send(str(e), ephemeral=True)
        await i.followup.send("별명을 저장했습니다.", ephemeral=True)
        if self.alias_id:
            if i.message and i.message.embeds and any(
                getattr(item, "custom_id", None) == f"alias:edit:{self.alias_id}"
                for row in i.message.components for item in row.children
            ):
                embed = i.message.embeds[0]
                embed.set_field_at(
                    1, name="등록 별명", value=discord.utils.escape_markdown(name), inline=False
                )
                await i.message.edit(embed=embed)
            return
        try:
            user = client.get_user(BOT_DEVELOPER_ID) or await client.fetch_user(BOT_DEVELOPER_ID)
            await user.send(
                embed=alias_embed(self.song["title"], name, i.user.id, stamp),
                view=AliasAdmin(key),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as exc:
            await ui.failure(i, exc, message="별명은 저장했지만 관리자 DM을 전송하지 못했습니다.")


def alias_rows(song=None, *, key=None):
    with db.connect() as conn:
        return conn.execute(
            """SELECT a.id, json_extract(s.data, '$.title'), a.name, a.author, a.created
               FROM aliases a JOIN songs s ON s.id=a.song
               WHERE a.song=COALESCE(?, (SELECT song FROM aliases WHERE id=?))
               ORDER BY a.id""",
            (song, key),
        ).fetchall()


def alias_page(rows, position):
    key, title, name, author, stamp = rows[position]
    embed = alias_embed(title, name, author, stamp)
    embed.title = "곡 별명 관리"
    embed.set_footer(text=f"{position + 1} / {len(rows)}")
    view = AliasAdmin(key, browse=True)
    view.prev.disabled = position == 0
    view.next.disabled = position == len(rows) - 1
    return dict(embed=embed, view=view)


class AliasAdmin(ui.View):
    def __init__(self, key, *, browse=False):
        super().__init__(timeout=None)
        self.key = key
        self.browse = browse
        if browse:
            self.prev.custom_id = f"alias:prev:{key}"
            self.next.custom_id = f"alias:next:{key}"
        else:
            self.remove_item(self.prev)
            self.remove_item(self.next)
        self.edit.custom_id = f"alias:edit:{key}"
        self.remove.custom_id = f"alias:remove:{key}"

    async def interaction_check(self, i):
        return i.user.id == BOT_DEVELOPER_ID and i.guild is None

    async def move(self, i, delta):
        rows = await asyncio.to_thread(alias_rows, key=self.key)
        if not rows:
            return await i.response.edit_message(content="이미 제거된 별명입니다.", view=None)
        current = next(j for j, row in enumerate(rows) if row[0] == self.key)
        await i.response.edit_message(**alias_page(rows, max(0, min(current + delta, len(rows) - 1))))

    @discord.ui.button(label="이전 별명", custom_id="alias:prev")
    async def prev(self, i, b):
        await self.move(i, -1)

    @discord.ui.button(label="다음 별명", custom_id="alias:next")
    async def next(self, i, b):
        await self.move(i, 1)

    @discord.ui.button(label="별칭 수정", custom_id="alias:edit", style=discord.ButtonStyle.primary)
    async def edit(self, i, b):
        await i.response.send_modal(AliasModal(alias_id=self.key))

    @discord.ui.button(label="별칭 제거", custom_id="alias:remove", style=discord.ButtonStyle.danger)
    async def remove(self, i, b):
        await i.response.defer()
        try:
            rows = await asyncio.to_thread(alias_rows, key=self.key) if self.browse else []
            await asyncio.to_thread(db.alias_change, None, None, i.user.id, self.key)
            await refresh_song_lookup()
            if len(rows) > 1:
                pos = next(j for j, row in enumerate(rows) if row[0] == self.key)
                rows.pop(pos)
                return await i.edit_original_response(**alias_page(rows, min(pos, len(rows) - 1)))
            await i.edit_original_response(content="제거된 별명입니다.", view=None)
        except ValueError as e:
            await i.followup.send(str(e), ephemeral=True)


class SongResultView(ui.View):
    def __init__(self, *, user_id, current_chart, current_p1_sheet, current_p2_sheet=None):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.update_chart(current_chart, current_p1_sheet, current_p2_sheet)

    def update_chart(self, chart, sheet, p2):
        self.current_chart, self.current_p1_sheet, self.current_p2_sheet = chart, sheet, p2
        self.current_key = get_selection_key(chart, sheet, p2)
        self.clear_items()
        if hasattr(self, "reroll"):
            self.add_item(self.reroll)
        self.add_item(self.note_scores)
        video = sheet.get("external")
        if video and len(video) <= 512:
            self.add_item(discord.ui.Button(label="채보영상", url=video))
        if not hasattr(self, "reroll"):
            self.add_item(self.add_alias)

    async def interaction_check(self, i):
        if i.user.id == self.user_id or (i.data or {}).get("custom_id") == self.note_scores.custom_id:
            return True
        await i.response.send_message("명령어를 실행한 사람만 사용할 수 있습니다.", ephemeral=True)
        return False

    @discord.ui.button(label="별명 추가", style=discord.ButtonStyle.primary)
    async def add_alias(self, i, b):
        await i.response.send_modal(AliasModal(self.current_chart))

    @discord.ui.button(label="노트 배점", style=discord.ButtonStyle.secondary)
    async def note_scores(self, i, b):
        chart = self.current_chart
        sheets = [self.current_p1_sheet, self.current_p2_sheet]
        if any(sheet and not sheet.get("noteCounts") for sheet in sheets):
            return await i.response.send_message("노트 수 데이터가 없습니다.", ephemeral=True)
        await ui.start(i, public=True)
        files = []
        for player, sheet in enumerate(sheets, 1):
            if sheet:
                raw = await asyncio.to_thread(art.note_image, chart, sheet)
                files.append(discord.File(BytesIO(raw), filename=f"notes-{player}P.png"))
        await i.edit_original_response(attachments=files)


class RandomSongResultView(SongResultView):
    def __init__(self, *, results, **kwargs):
        super().__init__(**kwargs)
        self.results = results

    @discord.ui.button(label="다시 뽑기", style=discord.ButtonStyle.primary)
    async def reroll(self, i, b):
        for _ in range(11):
            pick = choose_chart(self.results)
            if get_selection_key(*pick) != self.current_key:
                break
        self.update_chart(*pick)
        await i.response.edit_message(embed=make_song_embed(*pick), view=self)


@tree.command(name="랜덤선곡", description="밀크봇의 마이마이곡 랜덤픽")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.rename(options="옵션")
async def randsong(interaction: discord.Interaction, options: bool = False):
    if _song_lookup is None:
        return await interaction.response.send_message("곡 데이터를 준비 중입니다.", ephemeral=True)
    if options:
        return await interaction.response.send_modal(
            SongModal(SongFilterView(interaction.user.id, draw_song))
        )
    await draw_song(interaction, dict(difficulty=["master", "remaster"], diff_min=1, diff_max=15))


async def draw_song(interaction, filters, *, panel=False):
    if panel:
        ui.begin(interaction)
        await interaction.response.defer(thinking=False)
    else:
        await ui.start(interaction, public=True)
    results = await asyncio.to_thread(search_chart, songs=_song_lookup.songs, **filters)
    if not results:
        await ui.private_reply(interaction, "조건에 맞는 곡이 없습니다.")
        return False
    chart, p1, p2 = choose_chart(results)
    view = RandomSongResultView(
        user_id=interaction.user.id,
        results=results,
        current_chart=chart,
        current_p1_sheet=p1,
        current_p2_sheet=p2,
    )
    await interaction.edit_original_response(content=None, embed=make_song_embed(chart, p1, p2), view=view)
    return True


@tree.command(name="곡검색", description="곡명이나 대체어로 마이마이 곡을 검색합니다.")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.rename(song="곡", difficulty="난이도")
@app_commands.describe(
    song="곡명/대체어를 입력하고 DX, ST 또는 UTAGE 채보를 선택하세요.",
    difficulty="기본 MASTER, Re:MASTER가 없으면 MASTER로 표시합니다.",
)
@app_commands.choices(
    difficulty=[
        app_commands.Choice(name="BASIC", value="basic"),
        app_commands.Choice(name="ADVANCED", value="advanced"),
        app_commands.Choice(name="EXPERT", value="expert"),
        app_commands.Choice(name="MASTER", value="master"),
        app_commands.Choice(name="Re:MASTER", value="remaster"),
    ]
)
async def find_song(interaction: discord.Interaction, song: str, difficulty: str = "master") -> None:
    index = _song_lookup
    if index is None:
        await interaction.response.send_message(
            "곡 검색 데이터를 준비 중입니다. 잠시 후 다시 시도해주세요.", ephemeral=True
        )
        return
    try:
        chart, sheet, fallback = index.select(index.resolve_selection(song), difficulty)
    except ValueError as error:
        await interaction.response.send_message(str(error), ephemeral=True)
        return
    embed = make_song_embed(chart, sheet, None)
    if fallback:
        embed.description += "\n선택한 채보에 Re:MASTER가 없어 MASTER를 표시합니다."
    view = SongResultView(user_id=interaction.user.id, current_chart=chart, current_p1_sheet=sheet)
    await interaction.response.send_message(embed=embed, view=view)


@find_song.autocomplete("song")
async def autocomplete_song(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    if _song_lookup is None:
        return []
    return [
        app_commands.Choice(name=option["name"], value=option["value"])
        for option in _song_lookup.autocomplete(current)
    ]


@tree.command(name="겜플라이브", description="게임플라자 라이브 상태를 확인합니다.")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(
    guilds=True,
    dms=True,
    private_channels=True,
)
async def gameplaza_live(interaction: discord.Interaction) -> None:
    await ui.start(interaction, public=True)

    try:
        statuses = await asyncio.to_thread(get_gameplaza_machine_statuses)
    except YouTubeLiveError as exc:
        return await ui.failure(interaction, exc, message="유튜브 라이브 상태를 확인하지 못했습니다. 잠시 후 다시 시도해주세요.")

    checked_at = datetime.now(ZoneInfo("Asia/Seoul"))
    timestamp = checked_at.strftime("%Y-%m-%d %H:%M:%S")
    thumbnail_board = await asyncio.to_thread(
        build_gameplaza_thumbnail_board,
        statuses,
        timestamp,
    )
    file = discord.File(thumbnail_board, filename="gameplaza_live.jpg")
    embed = build_gameplaza_live_embed(statuses, checked_at)

    await interaction.edit_original_response(embed=embed, attachments=[file])


def _format_status(status: MachineStatus) -> str:
    if not status.is_live or status.live_url is None:
        return "[---]"

    return f"[{status.number}번기]({status.live_url})"


def build_gameplaza_live_embed(
    statuses: list[MachineStatus],
    checked_at: datetime,
) -> discord.Embed:
    live_count = sum(1 for status in statuses if status.is_live)
    embed = discord.Embed(
        title="게임플라자 라이브 상태",
        description=(
            f"[@GAMEPLAZA_C/streams]({GAMEPLAZA_YOUTUBE_URL})\n"
            f"확인 시각: {checked_at.strftime('%Y-%m-%d %H:%M KST')}\n"
            f"라이브: {live_count}/8"
        ),
    )
    embed.add_field(
        name="마이마이 디럭스",
        value=" / ".join(_format_status(status) for status in statuses[:5]),
        inline=False,
    )
    embed.add_field(
        name="츄니즘",
        value=" / ".join(_format_status(status) for status in statuses[5:]),
        inline=False,
    )
    embed.set_image(url="attachment://gameplaza_live.jpg")
    return embed


def deployment():
    def git(*args):
        return subprocess.check_output(
            ["git", *args], encoding="utf8", timeout=4, stderr=subprocess.DEVNULL
        ).strip()

    head = git("rev-parse", "HEAD")
    if head == git("rev-parse", "origin/main") and git("branch", "--show-current") == "main":
        return head, git("log", "-1", "--oneline")


async def notify_developer_update():
    try:
        current = await asyncio.to_thread(deployment)
        if not current:
            return
        commit, summary = current
        with db.connect() as conn:
            if conn.execute("SELECT 1 FROM state WHERE key='notified' AND value=?", (commit,)).fetchone():
                return
        user = client.get_user(BOT_DEVELOPER_ID) or await client.fetch_user(BOT_DEVELOPER_ID)
        await user.send(
            f"밀크봇 업데이트 완료!\n`{summary}`", allowed_mentions=discord.AllowedMentions.none()
        )
        with db.connect() as conn:
            conn.execute("REPLACE INTO state VALUES('notified',?)", (commit,))
        logging.info("업데이트 알림 완료 %s", commit[:10])
    except (OSError, subprocess.SubprocessError, discord.HTTPException):
        logging.warning("업데이트 알림 실패")


_listener = None
_ready_lock = asyncio.Lock()
rating_ui.register(tree, lambda: _song_lookup, autocomplete_song)
maimai_ui.register(tree, lambda: _song_lookup, lambda: _listener is not None)


@tree.error
async def command_error(i, error):
    if isinstance(error, app_commands.CheckFailure):
        return await i.response.send_message("명령어 실행 권한이 없습니다.", ephemeral=True)
    await ui.failure(i, error)


@client.event
async def on_ready():
    global _synced, _song_lookup_task, _listener, _emoji_ids
    async with _ready_lock:
        if _song_lookup_task is None or _song_lookup_task.done():
            await asyncio.to_thread(db.migrate)
            await refresh_song_lookup()
            _song_lookup_task = asyncio.create_task(keep_song_lookup_updated())
        if not _synced:
            with db.connect() as conn:
                for (key,) in conn.execute("SELECT id FROM aliases"):
                    client.add_view(AliasAdmin(key, browse=True))
            if maishift.configured() and _listener is None:
                try:
                    _listener = await maishift.listen()
                except (ValueError, OSError):
                    logging.warning("OAuth 콜백 설정을 확인하세요.")
            try:
                _emoji_ids = {e.id for e in await client.fetch_application_emojis() if e.available}
            except discord.HTTPException:
                _emoji_ids = set()
            await tree.sync()
            for guild in client.guilds:
                for command in await tree.fetch_commands(guild=guild):
                    if command.name in ("곡db갱신", "곡갱신") and command.type == discord.AppCommandType.chat_input:
                        await command.delete()
            _synced = True
            await notify_developer_update()
            logging.info("Milkbot ready")


if __name__ == "__main__":
    client.run(TOKEN, root_logger=True)
