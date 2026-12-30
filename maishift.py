"""maishift API v1. Public statistics and private, encrypted OAuth sessions."""

import base64
from concurrent.futures import Future
from functools import wraps
from copy import copy
from inspect import signature
from contextlib import closing, contextmanager
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from email.utils import parsedate_to_datetime
from math import ceil
from urllib.parse import urlencode, quote, unquote, urlsplit

from aiohttp import web
from cryptography.fernet import Fernet, InvalidToken
import requests

import maimai_db as store
from interactions import Problem, trace

BASE = "https://maimai.shiftpsh.com"
# ponytail: bounded lock stripes coalesce identical cache misses. Separate queues if busy.
locks = [threading.Lock() for _ in range(32)]
accounts = [threading.Lock() for _ in range(32)]
slots = threading.BoundedSemaphore(3)
pending = {}
NOTICE = "maishift 데이터"
NO_PUBLIC = "비공개이거나 존재하지 않는 프로필 또는 공개된 국제판 기록이 없는 계정입니다."
ONE_TARGET = "유저와 핸들 중 하나만 입력하세요."
profiles = {}
profile_lock = threading.Lock()


class Unavailable(Problem):
    def __init__(self, message="", *, reason=None):
        super().__init__(message)
        self.reason = reason

    def catalogue_message(self):
        # Never forward exception text, request headers or upstream response bodies.
        reason = self.reason
        if reason == "키 없음":
            return "마이시프트 API 키가 설정되지 않았습니다."
        if reason in ("HTTP 401", "HTTP 403"):
            return f"마이시프트 인증 또는 권한 오류 ({reason}). API 키와 앱 상태를 확인하세요."
        if reason in ("HTTP 429", "호출 제한"):
            return f"마이시프트 호출 한도에 도달했습니다 ({reason}). 잠시 후 다시 시도하세요."
        if reason and len(reason) == 8 and reason.startswith("HTTP ") and reason[5:].isdigit():
            kind = "외부 서버 오류" if reason[5] == "5" else "요청 오류"
            return f"마이시프트 {kind} ({reason})."
        if reason in ("응답 시간 초과", "연결 또는 응답 형식 오류"):
            return f"마이시프트 곡 목록 요청 실패 ({reason})."
        return "마이시프트 곡 목록을 확인할 수 없습니다."


class Revoked(ValueError):
    pass


def pace(cost, retry=0):
    # Leaky bucket in seconds of outstanding work. Limit bursts to 100 of 120 units.
    # Reserve the remaining 20 units for in-flight requests and clock skew.
    while True:
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = dict(db.execute("SELECT key,value FROM state WHERE key IN ('next','pause')"))
            now = time.time()
            debt = max(0, float(state.get("next", 0)) - now)
            pause = float(state.get("pause", 0)) - now
            if retry:
                db.execute("REPLACE INTO state VALUES('pause',?)", (str(now + max(retry, pause)),))
                return
            delay = max(pause, debt + cost / 2 - 50)
            if delay <= 0:
                db.execute("REPLACE INTO state VALUES('next',?)", (str(now + debt + cost / 2),))
                return
        if delay > 30:
            raise Unavailable("마이시프트 요청 한도에 도달했습니다. 잠시 후 다시 시도하세요.", reason="호출 제한")
        time.sleep(delay)


def retry_seconds(value):
    if not isinstance(value, str) or not value:
        return 0
    try:
        return int(value)
    except ValueError:
        try:
            return ceil(parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            return 0


def request(path, cost, token=None, form=None):
    key = os.getenv("MAISHIFT_API_KEY")
    if not key:
        raise Unavailable("관리자가 마이시프트 API 키를 설정해야 합니다.")
    headers = {"X-API-Key": key}
    if token:
        headers["Authorization"] = "Bearer " + token
    # Public profile and level queries can take over 40 seconds on a cold cache.
    timeout = 50 if path.startswith(("v1/me", "v1/profiles/", "v1/stats/level-charts?")) else 15
    songs = path.startswith("v1/songs?")
    if songs:
        timeout = 30
    failure = None
    with slots:
        personal = path.startswith(("v1/me", "v1/profiles/"))
        route = "개인 기록" if personal else ("곡" if songs else "통계/인증")
        attempts = 1 if form else (2 if personal else 3)  # An OAuth code or refresh token may already be spent.
        for attempt in range(attempts):
            pace(cost)
            started = time.monotonic()
            delay = 2**attempt
            try:
                r = requests.request(
                    "POST" if form else "GET",
                    BASE + "/api/" + path,
                    headers=headers,
                    data=form,
                    timeout=(4, timeout),
                    allow_redirects=False,
                )
                failure = f"HTTP {r.status_code}"
                trace(f"{route} {attempt + 1}/{attempts} {failure} {time.monotonic()-started:.2f}s")
                if songs:
                    logging.log(
                        logging.INFO if r.status_code == 200 else logging.WARNING,
                        "마이시프트 국제판 곡 목록 · 시도 %d/%d · %s · %.1f초",
                        attempt + 1, attempts, failure, time.monotonic() - started,
                    )
                if r.status_code == 429:
                    delay = max(delay, retry_seconds(r.headers.get("Retry-After")))
                    pace(0, delay)
                    if delay > 30:
                        break
                    continue
                if songs and 400 <= r.status_code < 500:
                    raise Unavailable("마이시프트 인증 또는 요청 오류입니다.", reason=failure)
                if path == "oauth/revoke" and r.status_code in (200, 204):
                    return {}
                if r.status_code == 200:
                    return r.json()
                if path.startswith("v1/profiles/") and r.status_code in (403, 404):
                    if (
                        r.status_code == 403
                        and r.json().get("error", {}).get("code") == "app_suspended"
                    ):
                        raise Unavailable("마이시프트 앱 이용이 정지되었습니다. 관리자에게 문의하세요.",reason=failure)
                    raise ValueError(NO_PUBLIC)
                if r.status_code in (400, 401) and (token or form):
                    error = r.json().get("error")
                    code = error.get("code") if isinstance(error, dict) else error
                    if code in ("invalid_token", "invalid_grant"):
                        raise Revoked("마이시프트 인증이 만료되었거나 철회되었습니다. 다시 연동하세요.")
                if r.status_code == 401:
                    raise Unavailable("마이시프트 인증에 실패했습니다.", reason=failure)
                if r.status_code == 403:
                    raise ValueError("마이시프트 조회 권한이 없습니다.")
                if r.status_code == 404 and personal:
                    raise ValueError("공개된 국제판 기록이 없습니다.")
                if r.status_code < 500:
                    raise Unavailable("마이시프트 요청을 처리할 수 없습니다.", reason=failure)
                delay = max(delay, retry_seconds(r.headers.get("Retry-After")))
                if songs and delay > 2:
                    logging.warning("마이시프트 곡 목록 Retry-After %d초", delay)
                if delay > (60 if songs or personal else 30):
                    break
            except requests.Timeout:
                failure = "응답 시간 초과"
            except (requests.RequestException, json.JSONDecodeError):
                failure = "연결 또는 응답 형식 오류"
            if not failure.startswith("HTTP "):
                trace(f"{route} {attempt+1}/{attempts} {failure} {time.monotonic()-started:.2f}s")
            if songs and not failure.startswith("HTTP "):
                logging.warning("마이시프트 국제판 곡 목록 · 시도 %d/%d · %s", attempt + 1, attempts, failure)
            if attempt + 1 < attempts:
                time.sleep(delay)
    if failure == "HTTP 429":
        message = "마이시프트 호출 한도에 도달했습니다. 잠시 후 다시 시도하세요."
    elif failure.startswith("HTTP 5"):
        message = "마이시프트 서버에 일시적인 문제가 발생했습니다. 잠시 후 다시 시도해 주세요."
    else:
        message = f"마이시프트 {failure}. 잠시 후 다시 시도하세요."
    raise Unavailable(message, reason=failure)


def public(path, cost, ttl, force=False, *, pending=None):
    with locks[hash(path) % len(locks)]:
        age, old = store.cache(path)
        if old is not None and age < ttl and not force:
            return old
        try:
            result = request("v1/" + path + ("&" if "?" in path else "?") + "region=intl", cost)
            if result["region"] != "intl":
                raise Unavailable("국제판 데이터가 아닙니다.")
            if path == "songs":
                if type(result.get("version")) is not int or not result["version"]:
                    raise Unavailable("국제판 곡 버전이 누락되었습니다.")
                if not result["songs"] or old and len(result["songs"]) < 0.9 * len(old["songs"]):
                    raise Unavailable("곡 데이터가 불완전합니다.")
                for song in result["songs"]:
                    if (
                        not song["charts"]
                        or song["type"] not in ("STANDARD", "DX")
                        or not 0 <= song["version"] < len(store.VERSIONS)
                        or not all(10 <= c["internalLevel"] <= 150 and c["id"] > 0 for c in song["charts"])
                    ):
                        raise Unavailable("채보 데이터가 불완전합니다.")
            elif "charts" not in result or "band" not in result:
                raise Unavailable("통계 응답 오류")
        except (Unavailable, KeyError, TypeError) as exc:
            if old is not None and pending is None:
                return old
            if isinstance(exc, Unavailable):
                raise
            raise Unavailable("마이시프트 응답을 사용할 수 없습니다.") from None
        if pending is None:
            store.save_cache(path, result)
        else:
            pending[path] = result
        return result


def cipher():
    try:
        return Fernet(os.environ["MAISHIFT_TOKEN_KEY"])
    except (KeyError, ValueError):
        raise Problem("관리자가 마이시프트 암호화 키를 설정해야 합니다.") from None


@contextmanager
def users():
    # Kept outside the catalogue backup so unlinking also removes cached records.
    path = store.DB.with_name("maishift-users.sqlite3")
    with closing(sqlite3.connect(path)) as db, db:
        if os.name != "nt":
            path.chmod(0o600)
        db.execute("PRAGMA secure_delete=ON")
        db.execute(
            "CREATE TABLE IF NOT EXISTS accounts(uid INTEGER PRIMARY KEY, player TEXT UNIQUE, secret BLOB)"
        )
        db.execute("CREATE TABLE IF NOT EXISTS mentions(uid INTEGER PRIMARY KEY, handle BLOB)")
        yield db


def save(uid, session):
    value = cipher().encrypt(json.dumps(session).encode())
    with users() as db:
        try:
            db.execute(
                """INSERT INTO accounts VALUES(?,?,?) ON CONFLICT(uid)
                DO UPDATE SET player=excluded.player, secret=excluded.secret""",
                (uid, hashlib.sha256(session["id"].encode()).hexdigest(), value),
            )
            if session.get("handle"):
                handle = cipher().encrypt(session["handle"].encode())
                db.execute("REPLACE INTO mentions VALUES(?,?)", (uid, handle))
            else:
                db.execute("DELETE FROM mentions WHERE uid=?", (uid,))
        except sqlite3.IntegrityError:
            raise ValueError("이미 다른 Discord 계정에 연결된 계정입니다.") from None


def load(uid):
    with users() as db:
        row = db.execute("SELECT secret FROM accounts WHERE uid=?", (uid,)).fetchone()
    if row:
        try:
            return json.loads(cipher().decrypt(row[0]))
        except InvalidToken:
            raise Problem("저장된 인증 정보를 읽을 수 없습니다. 관리자에게 문의하세요.") from None


def exchange(**form):
    data = request("oauth/token", 1, form=form)
    return dict(
        access=data["access_token"], refresh=data["refresh_token"], expires=time.time() + data["expires_in"]
    )


def forget(uid):
    with users() as db:
        db.execute("DELETE FROM mentions WHERE uid=?", (uid,))
        db.execute("DELETE FROM accounts WHERE uid=?", (uid,))


def refresh_access(uid, session):
    if session["expires"] <= time.time() + 60:
        session.update(exchange(grant_type="refresh_token", refresh_token=session["refresh"]))
        save(uid, session)
        return True
    return False


def expire_records():
    # Check dormant grants at most daily, without fetching play records.
    with users() as db:
        ids = db.execute("SELECT uid FROM accounts").fetchall()
    for (uid,) in ids:
        with accounts[uid % len(accounts)]:
            session = load(uid)
            if not session:
                continue
            now = time.time()
            if session.get("data") and now - session["cached"] >= 86400:
                session.pop("data")
                save(uid, session)
            if now - max(session.get("checked", 0), session.get("cached", 0)) < 86400:
                continue
            try:
                refresh_access(uid, session)
                me = request("v1/me?region=intl", 5, session["access"])
                if "handle" in session and me.get("playerId") == session["id"]:
                    session["handle"] = me.get("handle")
            except Revoked:
                forget(uid)
                continue
            except ValueError:
                continue
            session["checked"] = now
            save(uid, session)


def coalesced(read):
    """Share in-flight record reads, including failures. Never keep a completed response here."""
    running = {}
    guard = threading.Lock()
    identity = next(iter(signature(read).parameters))

    @wraps(read)
    def wrapped(*args, **kwargs):
        key = args[0] if args else kwargs[identity]
        with guard:
            job = running.get(key)
            if job is None:
                job = running[key] = Future()
                owner = True
            else:
                owner = False
        if not owner:
            trace("진행 중인 기록 조회 공유")
            error = job.exception()
            if error is not None:
                raise copy(error) from None
            return job.result()
        try:
            value = read(*args, **kwargs)
            job.set_result(value)
            return value
        except BaseException as exc:
            job.set_exception(exc)
            raise
        finally:
            with guard:
                running.pop(key)

    return wrapped


@coalesced
def player(uid, refresh=False):
    with accounts[uid % len(accounts)]:
        session = load(uid)
        if not session:
            return None
        old = session.get("data")
        ttl = min(86400, int(os.getenv("MAISHIFT_PLAYER_TTL", 600)))
        if (
            old
            and not old.get("stale")
            and type(old.get("version")) is int
            and time.time() - session["cached"] < (min(ttl, 10) if refresh else ttl)
        ):
            trace(f"본인 기록 캐시 적중 · {time.time() - session['cached']:.0f}s")
            return old
        trace(
            "본인 기록 캐시 "
            + ("없음" if not old else "stale" if old.get("stale") else "만료 또는 버전 확인")
        )
        try:
            refresh_access(uid, session)
            me = request("v1/me?region=intl", 5, session["access"])
            if me["playerId"] != session["id"]:
                raise Problem("계정 정보가 일치하지 않습니다.")
            records = request("v1/me/records?region=intl", 10, session["access"])
            if records["region"] != "intl" or not me.get("profile"):
                raise ValueError("국제판 기록이 없습니다.")
            data = dict(
                version=records["version"],
                handle=records.get("handle") or me.get("handle") or "",
                rating=me["profile"]["rating"],
                syncedAt=records["syncedAt"],
                records=records["records"],
                best=records["best"],
            )
            if (
                type(data["version"]) is not int
                or not isinstance(data["records"], list)
                or not isinstance(data["best"], dict)
            ):
                raise Problem("최신 개인 기록이 불완전합니다.")
            session.update(data=data, cached=time.time())
            if "handle" in session:
                session["handle"] = me.get("handle")
            save(uid, session)
            return data
        except (TypeError, KeyError):
            raise Problem("마이시프트 계정이나 개인 기록 정보가 누락되었습니다.") from None
        except Revoked:
            forget(uid)
            raise
        except Unavailable as exc:
            raise Unavailable("최신 개인 기록 조회 실패 · " + str(exc), reason=exc.reason) from exc


def parse_handle(value):
    value = value.strip()
    error = "마이시프트 핸들 또는 https://maimai.shiftpsh.com/profile/핸들 형식으로 입력하세요."
    if "/" in value:
        try:
            url = urlsplit(value)
        except ValueError:
            raise ValueError(error) from None
        parts = url.path.strip("/").split("/")
        if len(parts) == 3 and parts[0] in ("ko", "en", "ja", "zh", "zh-TW", "zh-CN"):
            parts = parts[1:]
        if (
            url.scheme != "https"
            or url.netloc.lower() != "maimai.shiftpsh.com"
            or len(parts) != 2
            or parts[0] != "profile"
        ):
            raise ValueError(error)
        value = unquote(parts[1])
    else:
        value = value.removeprefix("@")
    if not 1 <= len(value) <= 32 or value in (".", "..") or not all(c.isalnum() or c in "._-" for c in value):
        raise ValueError(error)
    return value


def expire_profiles():
    with profile_lock:
        for key, (stamp, _) in list(profiles.items()):
            if time.monotonic() - stamp >= 60:
                del profiles[key]


@coalesced
def public_player(handle, refresh=False):
    # Only public endpoints. Never persist these responses or fall back to stale records.
    path = "v1/profiles/" + quote(handle, safe="")
    ttl = min(10 if refresh else 60, int(os.getenv("MAISHIFT_PLAYER_TTL", 600)))
    with locks[hash(path) % len(locks)]:
        with profile_lock:
            cached = profiles.get(handle)
            if cached and not cached[1].get("stale") and time.monotonic() - cached[0] < ttl:
                trace("공개 기록 캐시 적중")
                return cached[1]
            trace("공개 기록 캐시 만료 또는 없음")
        me = request(path + "?region=intl", 5)
        if (
            not isinstance(me, dict)
            or not isinstance(me.get("profile"), dict)
            or me.get("region") != "intl"
            or me.get("handle") != handle
        ):
            raise ValueError(NO_PUBLIC)
        data = request(path + "/records?region=intl", 10)
        if (
            not isinstance(data, dict)
            or data.get("handle") != handle
            or data.get("region") != "intl"
            or not data.get("records")
        ):
            raise ValueError(NO_PUBLIC)
        if (
            type(data.get("version")) is not int
            or not isinstance(me["profile"].get("rating"), int)
            or not data.get("syncedAt")
            or not isinstance(data["records"], list)
            or not all(
                isinstance(r, dict)
                and {"chartId", "title", "type", "difficulty", "internalLevel", "achievement", "rating"}
                <= r.keys()
                for r in data["records"]
            )
            or not isinstance(data.get("best"), dict)
            or not all(isinstance(data["best"].get(k), list) for k in ("old", "new"))
        ):
            raise Problem("공개 기록 정보가 불완전합니다. 나중에 다시 시도하세요.")
        data = dict(data, rating=me["profile"]["rating"])
        with profile_lock:
            if len(profiles) >= 16:
                profiles.pop(next(iter(profiles)))
            profiles[handle] = (time.monotonic(), data)
        return data


def cached_player(uid, user=None, handle=""):
    # A modal must open within 3 s. Only prefill from a local, unexpired snapshot.
    ttl = min(86400, int(os.getenv("MAISHIFT_PLAYER_TTL", 600)))
    if user is not None:
        handle = mention_handle(user)
    if handle:
        with profile_lock:
            cached = profiles.get(parse_handle(handle))
            data = cached[1] if cached and time.monotonic() - cached[0] < min(ttl, 60) else None
    else:
        session = load(uid)
        data = session.get("data") if session and time.time() - session.get("cached", 0) < ttl else None
    return data if data and not data.get("stale") else None


def mention_handle(user):
    with users() as db:
        row = db.execute("SELECT handle FROM mentions WHERE uid=?", (user.id,)).fetchone()
    if not row:
        raise ValueError("연동된 공개 핸들이 없습니다. 마이시프트 핸들을 직접 입력하세요.")
    try:
        return cipher().decrypt(row[0]).decode()
    except InvalidToken:
        raise Problem("연동 정보를 확인할 수 없습니다. 핸들을 직접 입력하세요.") from None


def target_player(uid, user=None, handle="", *, refresh=False):
    if user is not None:
        if handle:
            raise ValueError(ONE_TARGET)
        handle = mention_handle(user)
    if handle:
        return public_player(parse_handle(handle), refresh)
    return player(uid, refresh=refresh)


_catalogue_lock = threading.Lock()
_next_repair = 0.0


def compatible_player(uid, user=None, handle=""):
    """Try one repair of the older snapshot only, never a recursive retry."""
    global _next_repair
    data = target_player(uid, user, handle)
    if not data:
        return None
    age, catalogue = store.cache("songs")
    version = (catalogue or {}).get("version")
    actual = data.get("version")
    trace(
        f"기록 버전 {actual if type(actual) is int else type(actual).__name__} · 곡 DB {version if type(version) is int else type(version).__name__} · DB 경과 {age:.0f}s"
    )
    if data.get("stale"):
        raise Problem("최신 개인 기록을 조회하지 못했습니다.")
    if type(version) is not int or not version or (type(actual) is int and actual > version):
        with _catalogue_lock:
            version = (store.cache("songs")[1] or {}).get("version")
            if (
                type(version) is not int or not version or (type(actual) is int and actual > version)
            ) and time.monotonic() >= _next_repair:
                _next_repair = time.monotonic() + 300
                trace("곡 DB 버전 자동 갱신")
                try:
                    store.refresh(version_only=True)
                except Problem:
                    raise
                except (ValueError, requests.RequestException, sqlite3.Error) as exc:
                    raise Problem("국제판 곡 DB 버전 갱신에 실패했습니다. 잠시 후 다시 시도하세요.") from exc
                version = (store.cache("songs")[1] or {}).get("version")
    elif type(actual) is not int or actual < version:
        trace("개인 기록 버전 다시 확인")
        data = target_player(uid, user, handle, refresh=True)
    if type(version) is not int or not version:
        raise Problem("곡 DB의 국제판 버전 정보가 없습니다.")
    if not data or data.get("stale") or type(data.get("version")) is not int:
        raise Problem("최신 개인 기록의 버전을 확인할 수 없습니다.")
    if data["version"] != version:
        raise Problem("개인 기록과 곡 DB의 국제판 버전이 다릅니다. 잠시 후 다시 시도하세요.")
    return data


def shareable_player(uid, user=None, handle="", *, auto=True):
    """Publish only data obtained from public endpoints."""
    lookup = compatible_player if auto else target_player
    if user or handle:
        return lookup(uid, user, handle), False
    linked = (load(uid) or {}).get("handle")
    if linked:
        try:
            return lookup(uid, None, linked), False
        except ValueError as exc:
            if str(exc) != NO_PUBLIC:
                raise
    return lookup(uid), True


def current_index(index, data):
    # A repair can commit before the periodic in-memory reload.
    if index and getattr(index, "version", data["version"]) != data["version"]:
        index = store.index()
        if not index or index.version != data["version"]:
            raise Problem("개인 기록과 곡 DB의 국제판 버전이 다릅니다.")
    return index


def unlink(uid):
    with accounts[uid % len(accounts)]:
        session = load(uid)
        if not session:
            return "연동된 계정이 없습니다."
        forget(uid)
        try:
            request("oauth/revoke", 1, form={"token": session["refresh"]})
        except Unavailable as exc:
            raise Problem("저장된 정보를 삭제했습니다. 마이시프트 설정에서도 앱 권한을 해제하세요.") from exc
        except ValueError:
            return "저장된 정보를 삭제했습니다. 마이시프트 설정에서도 앱 권한을 해제하세요."
        return "연동을 해제하고 저장된 기록을 삭제했습니다."


def configured():
    return all(os.getenv("MAISHIFT_" + x) for x in ("API_KEY", "CLIENT_ID", "REDIRECT_URI", "TOKEN_KEY"))


def start(uid):
    if not configured():
        raise ValueError(
            "관리자가 마이시프트 API 키, 클라이언트 ID, 리디렉션 주소와 암호화 키를 설정해야 합니다."
        )
    cipher()
    for key, item in list(pending.items()):
        if item["expires"] < time.time() or item["uid"] == uid:
            pending.pop(key)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    pending[state] = dict(uid=uid, verifier=verifier, expires=time.time() + 600)
    return state, BASE + "/oauth/authorize?" + urlencode(
        dict(
            response_type="code",
            client_id=os.environ["MAISHIFT_CLIENT_ID"],
            redirect_uri=os.environ["MAISHIFT_REDIRECT_URI"],
            scope="records offline.access",
            state=state,
            code_challenge=challenge,
            code_challenge_method="S256",
        ),
        quote_via=quote,
    )


async def callback(req):
    item = pending.get(req.query.get("state", ""))
    if (
        not item
        or item["expires"] < time.time()
        or "code" in item
        or not req.query.get("code")
        or "error" in req.query
    ):
        raise web.HTTPBadRequest(text="유효하지 않거나 만료된 요청입니다. Discord에서 다시 연동하세요.")
    item.update(code=req.query["code"], pin=secrets.token_hex(5))
    return web.Response(
        text=f"밀크봇 확인 번호  {item['pin']}\n본인이 시작한 Discord 연동 창에만 입력하세요. 타인에게 공유하지 마세요.",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


def consume(state, uid, pin):
    item = pending.get(state)
    if not item or item["uid"] != uid or item["expires"] < time.time() or "pin" not in item:
        raise ValueError("먼저 연동 링크에서 인증을 완료하세요. 만료 시 다시 시작하세요.")
    pending.pop(state)
    if not secrets.compare_digest(pin.strip().encode(), item["pin"].encode()):
        raise ValueError("확인 번호가 일치하지 않습니다. 다시 시작하세요.")
    return item


def finish(item):
    uid = item["uid"]
    with accounts[uid % len(accounts)]:
        if load(uid):
            raise ValueError("기존 연동을 먼저 해제하세요.")
        session = exchange(
            grant_type="authorization_code",
            code=item["code"],
            code_verifier=item["verifier"],
            redirect_uri=os.environ["MAISHIFT_REDIRECT_URI"],
        )
        try:
            session["checked"] = time.time()
            me = request("v1/me?region=intl", 5, session["access"])
            session.update(id=me["playerId"], handle=me.get("handle"))
            save(uid, session)
        except Exception:
            request("oauth/revoke", 1, form={"token": session["refresh"]})
            raise


async def listen():
    uri = urlsplit(os.environ["MAISHIFT_REDIRECT_URI"])
    if uri.scheme != "https" and not (uri.scheme == "http" and uri.hostname in ("localhost", "127.0.0.1")):
        raise ValueError("HTTPS redirect required")
    app = web.Application()
    app.router.add_get(uri.path, callback, allow_head=False)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", int(os.getenv("MAISHIFT_PORT", 8765))).start()
    return runner
