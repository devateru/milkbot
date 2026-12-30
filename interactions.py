"""Discord responses and bounded, opt-in diagnostics. Never collect raw payloads or locals."""

import asyncio
import contextvars
import io
import logging
import os
from collections import OrderedDict, deque
from datetime import datetime
from pathlib import Path
import secrets
import re
import subprocess
import time
import traceback
from zoneinfo import ZoneInfo

import discord

_events = contextvars.ContextVar("events", default=None)
_reports = OrderedDict()
_sent = deque(maxlen=10)
_sending = asyncio.Lock()
GENERIC = "처리 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."


class Problem(ValueError):
    """Only fixed, user-safe messages belong here."""


def begin(i):
    events = deque(maxlen=16)
    if not isinstance(i.extras, dict):
        i.extras = {}
    i.extras["events"] = events
    _events.set(events)


def redact(value):
    # Details already come from an allowlist. Defend against accidental credentials in labels too.
    for key in (
        "DISCORD_TOKEN",
        "MAISHIFT_API_KEY",
        "MAISHIFT_TOKEN_KEY",
        "DUCKDNS_TOKEN",
        "YOUTUBE_API_KEY",
    ):
        secret = os.getenv(key)
        if secret and len(secret) >= 6:
            value = value.replace(secret, "[생략]")
    return re.sub(
        r"(?im)https?://\S+|(?:authorization|bearer|access.?token|refresh.?token|api.?key|code|state|verifier|pin|secret|token)\s*[:= ]+[^\n]*|-----BEGIN [^\n]*KEY-----[\s\S]*|[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{20,}|[A-Za-z0-9_=-]{36,}",
        "[생략]",
        value,
    )


def trace(line):
    events = _events.get()
    if events is not None:
        events.append(redact(line)[:180])


async def start(i, *, public=False):
    begin(i)
    i.extras["progress"] = not public
    i.extras["public_pending"] = public
    await i.response.defer(thinking=True, ephemeral=not public)


async def private_reply(i, content, **kwargs):
    # Resolve the public defer before sending anything sensitive.
    if i.extras.pop("public_pending", False):
        await i.edit_original_response(content="처리 중…", embed=None, view=None)
        await i.delete_original_response()
    return await i.followup.send(content, ephemeral=True, wait=True, **kwargs)


async def result(i, *, private=False, **kwargs):
    # Discord treats the first followup after defer as an edit, retaining the original visibility.
    if not private:
        await i.edit_original_response(content="결과를 전송하고 있습니다…", view=None)
    msg = await i.followup.send(ephemeral=private, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
    i.extras["progress"] = False
    if not private:
        try:
            await i.delete_original_response()
        except discord.HTTPException:
            pass
    return msg


class View(discord.ui.View):
    async def on_error(self, i, error, item):
        await failure(i, error, button=getattr(item, "label", None))


class Modal(discord.ui.Modal):
    async def on_error(self, i, error):
        await failure(i, error, button=self.title)


def options(items):
    for item in items:
        if item.get("options"):
            yield from options(item["options"])
        elif "value" in item:
            # No free text (including handles, URLs, song names or credentials).
            key = item.get("name", "")
            value = item["value"]
            if key not in {
                "옵션",
                "유저",
                "핸들",
                "곡",
                "곡제목",
                "난이도",
                "상수",
                "목표레이팅",
                "갱신곡포함",
            }:
                continue
            yield f"{key}={value if type(value) in (bool, int, float) else '[생략]'}"


def diagnostics(i, error, message, button):
    now = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M:%S KST")
    command = (
        getattr(i.command, "qualified_name", None)
        or getattr(getattr(i.message, "interaction", None), "name", None)
        or i.extras.get("command", "컴포넌트")
    )
    args = ", ".join(options((i.data or {}).get("options", [])))
    lines = [
        f"{now} · /{command} {args}",
        f"버튼 {button or '—'}",
        f"실행자 {i.user.display_name[:50]} ({i.user.id})",
        f"서버 {i.guild_id or 'DM'} · 채널 {i.channel_id}",
        f"표시 {message}",
        f"예외 {type(error).__name__} · {str(error) if isinstance(error, Problem) else '[외부·내부 원문 비공개]'}",
        "Traceback (호출 위치)",
    ]
    # File, function and line only. Source text and exception arguments may contain credentials.
    if error.__cause__:
        lines.append(f"원인 {type(error.__cause__).__name__}")
    for frame, line in list(traceback.walk_tb(error.__traceback__))[-20:] if error.__traceback__ else ():
        lines.append(f"  {Path(frame.f_code.co_filename).name}:{line} {frame.f_code.co_name}")
    lines.extend(["요청 로그", *i.extras.get("events", [])])
    return redact("\n".join(lines))[:6400]


def commit():
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, timeout=2).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


class Report(discord.ui.View):
    def __init__(self, uid, message, detail):
        super().__init__(timeout=600)
        self.uid, self.message = uid, message
        self.key = secrets.token_hex(6)
        self.busy = self.sent = False
        self.origin = None
        if len(_reports) >= 64:
            _reports.popitem(last=False)
        _reports[self.key] = (time.monotonic() + 600, detail)

    async def on_timeout(self):
        _reports.pop(self.key, None)
        if self.origin and not self.sent:
            try:
                await self.origin.edit(content=self.message + "\n신고 시간이 만료되었습니다.", view=None)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="관리자한테 로그 보내기", style=discord.ButtonStyle.secondary)
    async def send(self, i, button):
        if i.user.id != self.uid:
            return await i.response.send_message("오류가 발생한 사용자만 신고할 수 있습니다.", ephemeral=True)
        if self.sent or self.busy:
            return await i.response.defer()
        expiry, detail = _reports.get(self.key, (0, ""))
        if time.monotonic() >= expiry:
            return await i.response.edit_message(
                content=self.message + "\n신고 시간이 만료되었습니다.", view=None
            )
        self.busy = True
        try:
            await i.response.defer()
            async with _sending:
                now = time.monotonic()
                if sum(t > now - 60 for _, t in _sent) >= 10 or any(
                    u == self.uid and t > now - 15 for u, t in _sent
                ):
                    return await i.followup.send("잠시 후 다시 신고해 주세요.", ephemeral=True)

                admin_id = int(os.environ["BOT_DEVELOPER_ID"])
                admin = i.client.get_user(admin_id) or await i.client.fetch_user(admin_id)
                text = f"밀크봇 오류 신고 · {self.key}\n{detail}\nGit {await asyncio.to_thread(commit)}"
                params = {"allowed_mentions": discord.AllowedMentions.none()}
                if len(text) > 1850:
                    params["file"] = discord.File(io.BytesIO(text.encode()), filename=f"{self.key}.txt")
                    text = f"밀크봇 오류 신고 · {self.key}"
                await admin.send(text, **params)
                _sent.append((self.uid, now))
                self.sent = True
                _reports.pop(self.key, None)
        except (discord.HTTPException, OSError, asyncio.TimeoutError, ValueError, KeyError):
            return await i.followup.send("관리자 DM 전송 실패 · 잠시 후 다시 시도하세요.", ephemeral=True)
        finally:
            self.busy = False
        await i.edit_original_response(
            content=self.message + "\n관리자에게 오류 로그를 전송했습니다.", view=None
        )
        self.stop()


async def failure(i, error, *, button=None, message=None):
    if not isinstance(i.extras, dict):
        begin(i)
    error = getattr(error, "original", error)
    message = redact(message or (str(error) if isinstance(error, Problem) else GENERIC))
    view = Report(i.user.id, message, diagnostics(i, error, message, button))
    logging.warning(
        "요청 오류 %s %s %s", view.key, type(error).__name__, " / ".join(i.extras.get("events", []))
    )
    if i.extras.get("progress"):
        view.origin = await i.edit_original_response(content=message, embed=None, view=view)
    elif not i.response.is_done():
        await i.response.send_message(message, view=view, ephemeral=True)
        view.origin = await i.original_response()
    else:
        view.origin = await private_reply(i, message, view=view)
