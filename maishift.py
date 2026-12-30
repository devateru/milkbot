"""maishift API v1. Public statistics and private, encrypted OAuth sessions."""

import base64
from contextlib import closing, contextmanager
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlencode, quote, urlsplit

from aiohttp import web
from cryptography.fernet import Fernet, InvalidToken
import requests

import maimai_db as store

BASE = "https://maimai.shiftpsh.com"
# ponytail: bounded lock stripes coalesce identical cache misses. Separate queues if busy.
locks = [threading.Lock() for _ in range(32)]
accounts = [threading.Lock() for _ in range(32)]
slots = threading.BoundedSemaphore(3)
pending = {}
NOTICE = "maishift 데이터"


class Unavailable(ValueError):
    def __init__(self, message="", *, reason=None):
        super().__init__(message)
        self.reason = reason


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
            raise Unavailable("마이시프트 요청 한도에 도달했습니다. 잠시 후 다시 시도하세요.")
        time.sleep(delay)


def request(path, cost, token=None, form=None):
    key = os.getenv("MAISHIFT_API_KEY")
    if not key:
        raise Unavailable("관리자가 마이시프트 API 키를 설정해야 합니다.")
    headers = {"X-API-Key": key}
    if token:
        headers["Authorization"] = "Bearer " + token
    failure = None
    with slots:
        for attempt in range(3):
            pace(cost)
            try:
                r = requests.request(
                    "POST" if form else "GET",
                    BASE + "/api/" + path,
                    headers=headers,
                    data=form,
                    timeout=(4, 30 if path.startswith("v1/songs?") else 15),
                    allow_redirects=False,
                )
                failure = f"HTTP {r.status_code}"
                if r.status_code == 429:
                    pace(0, max(2**attempt, int(r.headers.get("Retry-After", "1"))))
                    continue
                if path == "oauth/revoke" and r.status_code in (200, 204):
                    return {}
                if r.status_code == 200:
                    return r.json()
                if r.status_code in (400, 401) and (token or form):
                    error = r.json().get("error")
                    code = error.get("code") if isinstance(error, dict) else error
                    if code in ("invalid_token", "invalid_grant"):
                        raise Revoked("마이시프트 인증이 만료되었거나 철회되었습니다. 다시 연동하세요.")
                if r.status_code < 500:
                    raise ValueError("마이시프트 인증 또는 요청을 확인하세요. 만료 시 다시 연동하세요.")
            except requests.Timeout:
                failure = "응답 시간 초과"
            except (requests.RequestException, json.JSONDecodeError):
                failure = "연결 또는 응답 형식 오류"
            if form:  # never retry a potentially spent code or rotating refresh token
                break
            time.sleep(2**attempt)
    raise Unavailable("마이시프트에 연결하지 못했습니다. 잠시 후 다시 시도하세요.", reason=failure)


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
            if old is not None and not (force and pending is not None):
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
        raise ValueError("관리자가 마이시프트 암호화 키를 설정해야 합니다.") from None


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
        except sqlite3.IntegrityError:
            raise ValueError("이미 다른 Discord 계정에 연결된 계정입니다.") from None


def load(uid):
    with users() as db:
        row = db.execute("SELECT secret FROM accounts WHERE uid=?", (uid,)).fetchone()
    if row:
        try:
            return json.loads(cipher().decrypt(row[0]))
        except InvalidToken:
            raise ValueError("저장된 인증 정보를 읽을 수 없습니다. 관리자에게 문의하세요.") from None


def exchange(**form):
    data = request("oauth/token", 1, form=form)
    return dict(
        access=data["access_token"], refresh=data["refresh_token"], expires=time.time() + data["expires_in"]
    )


def forget(uid):
    with users() as db:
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
                if not refresh_access(uid, session):
                    request("v1/me?region=intl", 5, session["access"])
            except Revoked:
                forget(uid)
                continue
            except ValueError:
                continue
            session["checked"] = now
            save(uid, session)


def player(uid, refresh=False):
    with accounts[uid % len(accounts)]:
        session = load(uid)
        if not session:
            return None
        old = session.get("data")
        ttl = min(86400, int(os.getenv("MAISHIFT_PLAYER_TTL", 600)))
        if (
            old
            and "version" in old
            and time.time() - session["cached"] < (min(ttl, 10) if refresh else ttl)
        ):
            return old
        try:
            refresh_access(uid, session)
            me = request("v1/me?region=intl", 5, session["access"])
            if me["playerId"] != session["id"]:
                raise ValueError("계정 정보가 일치하지 않습니다.")
            records = request("v1/me/records?region=intl", 10, session["access"])
            if records["region"] != "intl" or not me.get("profile"):
                raise ValueError("국제판 기록이 없습니다.")
            data = dict(
                version=records.get("version"),
                handle=records.get("handle") or me.get("handle") or "",
                rating=me["profile"]["rating"],
                syncedAt=records["syncedAt"],
                records=records["records"],
                best=records["best"],
            )
            session.update(data=data, cached=time.time())
            save(uid, session)
            return data
        except (TypeError, KeyError):
            raise ValueError("마이시프트 계정이나 개인 기록 정보가 누락되었습니다.") from None
        except Revoked:
            forget(uid)
            raise
        except Unavailable:
            if old and time.time() - session["cached"] < 86400:
                return dict(old, stale=True)
            raise


def unlink(uid):
    with accounts[uid % len(accounts)]:
        session = load(uid)
        if not session:
            return "연동된 계정이 없습니다."
        forget(uid)
        try:
            request("oauth/revoke", 1, form={"token": session["refresh"]})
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
            session["id"] = request("v1/me?region=intl", 5, session["access"])["playerId"]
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
