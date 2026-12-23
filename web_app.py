"""网页版视频聊天：手机/电脑浏览器访问，HTTPS + WebSocket + WebRTC 信令。

- 账号/好友关系复用 im_server.db，与桌面版密码哈希完全兼容。
- AI 对话在服务端调用大模型，浏览器端不需要 API Key。
- 视频走浏览器间 WebRTC，本服务只转发信令（SDP / ICE / 呼叫）。
"""
import asyncio
import datetime
import ipaddress
import os
import secrets
import socket
import sqlite3
import ssl
import time

from aiohttp import web, WSMsgType
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

import config
import im as im_mod
from chat import ChatSession

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "im_server.db")
WEB_DIR = os.path.join(HERE, "web")
CERT_DIR = os.path.join(HERE, "certs")
CERT_PATH = os.path.join(CERT_DIR, "cert.pem")
KEY_PATH = os.path.join(CERT_DIR, "key.pem")
PORT = 8443

SESSIONS = {}      # token -> 用户名
CONNS = {}         # 用户名 -> WebSocket
AI_SESSIONS = {}   # 用户名 -> ChatSession


def _db():
    return sqlite3.connect(DB_PATH)


def init_db():
    con = _db()
    try:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                salt TEXT NOT NULL,
                pass_hash TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS friends (
                a TEXT NOT NULL,
                b TEXT NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY (a, b)
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                a TEXT NOT NULL,
                b TEXT NOT NULL,
                text TEXT NOT NULL,
                ts REAL NOT NULL,
                unread INTEGER NOT NULL DEFAULT 1
            );
            """
        )
        con.commit()
    finally:
        con.close()


def _friend_list(user):
    con = _db()
    try:
        rows = con.execute(
            "SELECT b FROM friends WHERE a=? AND status='accepted' "
            "UNION SELECT a FROM friends WHERE b=? AND status='accepted' "
            "ORDER BY 1", (user, user)).fetchall()
    finally:
        con.close()
    return [{"name": r[0], "online": r[0] in CONNS} for r in rows]


def _is_friend(user, who):
    con = _db()
    try:
        return con.execute(
            "SELECT 1 FROM friends WHERE a=? AND b=? AND status='accepted'",
            (user, who)).fetchone() is not None
    finally:
        con.close()


def _all_users(user):
    con = _db()
    try:
        rows = con.execute("SELECT username FROM users ORDER BY username").fetchall()
    finally:
        con.close()
    friends = {f["name"] for f in _friend_list(user)}
    return [{"name": r[0], "online": r[0] in CONNS,
             "friend": r[0] in friends or r[0] == user} for r in rows]


async def push(user, msg):
    ws = CONNS.get(user)
    if ws is not None and not ws.closed:
        try:
            await ws.send_json(msg)
        except Exception:
            pass


def ensure_cert():
    """首次运行自动生成自签名证书；手机浏览器需信任一次才能用摄像头。"""
    os.makedirs(CERT_DIR, exist_ok=True)
    if os.path.exists(CERT_PATH) and os.path.exists(KEY_PATH):
        return CERT_PATH, KEY_PATH
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "视频聊天")])
    now = datetime.datetime.utcnow()
    san = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]
    try:
        lan_ip = socket.gethostbyname(socket.gethostname())
        san.append(x509.IPAddress(ipaddress.IPv4Address(lan_ip)))
    except Exception:
        pass
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .sign(key, hashes.SHA256())
    )
    with open(KEY_PATH, "wb") as f:
        f.write(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption()))
    with open(CERT_PATH, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    return CERT_PATH, KEY_PATH


async def index(request):
    return web.FileResponse(os.path.join(WEB_DIR, "index.html"))


async def api_register(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "detail": "请求格式错误"})
    user = str(data.get("user", "")).strip()
    pwd = str(data.get("pass", ""))
    if not user or not pwd:
        return web.json_response({"ok": False, "detail": "账号和密码不能为空"})
    if len(user) > 24:
        return web.json_response({"ok": False, "detail": "用户名过长"})
    salt = im_mod.new_salt()
    con = _db()
    try:
        con.execute(
            "INSERT INTO users(username,salt,pass_hash,created_at) VALUES(?,?,?,?)",
            (user, salt, im_mod.password_hash(pwd, salt), time.time()))
        con.commit()
    except sqlite3.IntegrityError:
        return web.json_response({"ok": False, "detail": "用户名已存在"})
    finally:
        con.close()
    return web.json_response({"ok": True})


async def api_login(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "detail": "请求格式错误"})
    user = str(data.get("user", "")).strip()
    pwd = str(data.get("pass", ""))
    con = _db()
    try:
        row = con.execute(
            "SELECT salt,pass_hash FROM users WHERE username=?", (user,)).fetchone()
    finally:
        con.close()
    if row is None or row[1] != im_mod.password_hash(pwd, row[0]):
        return web.json_response({"ok": False, "detail": "用户名或密码错误"})
    token = secrets.token_hex(16)
    SESSIONS[token] = user
    return web.json_response({"ok": True, "token": token, "user": user})


async def _handle(user, data, ws):
    t = data.get("type")

    if t == "LIST_FRIENDS":
        await ws.send_json({"type": "FRIENDS", "friends": _friend_list(user)})
        return

    if t == "LIST_USERS":
        kw = str(data.get("keyword", "")).strip().lower()
        users = [u for u in _all_users(user) if not kw or kw in u["name"].lower()]
        await ws.send_json({"type": "USERS", "users": users})
        return

    if t == "ADD_FRIEND":
        target = str(data.get("target", "")).strip()
        if not target or target == user:
            await ws.send_json({"type": "ERROR", "detail": "用户名无效"})
            return
        con = _db()
        try:
            if con.execute("SELECT 1 FROM users WHERE username=?", (target,)).fetchone() is None:
                await ws.send_json({"type": "ERROR", "detail": "对方账号不存在"})
                return
            row = con.execute(
                "SELECT status FROM friends WHERE a=? AND b=?", (user, target)).fetchone()
            if row and row[0] == "accepted":
                await ws.send_json({"type": "ERROR", "detail": "已经是好友"})
                return
            con.execute(
                "INSERT OR REPLACE INTO friends(a,b,status) VALUES(?,?,'pending')",
                (user, target))
            con.commit()
        finally:
            con.close()
        await push(target, {"type": "FRIEND_REQUEST", "from": user})
        await ws.send_json({"type": "ADD_FRIEND_OK", "detail": "好友申请已发送"})
        return

    if t == "ACCEPT_FRIEND":
        who = str(data.get("from", "")).strip()
        con = _db()
        try:
            if con.execute(
                    "SELECT 1 FROM friends WHERE a=? AND b=?", (who, user)).fetchone() is None:
                await ws.send_json({"type": "ERROR", "detail": "没有该申请"})
                return
            con.execute(
                "INSERT OR REPLACE INTO friends(a,b,status) VALUES(?,?,'accepted')",
                (who, user))
            con.execute(
                "INSERT OR REPLACE INTO friends(a,b,status) VALUES(?,?,'accepted')",
                (user, who))
            con.commit()
        finally:
            con.close()
        await push(who, {"type": "FRIEND_ACCEPTED", "from": user})
        await ws.send_json({"type": "ACCEPT_FRIEND_OK"})
        await ws.send_json({"type": "FRIENDS", "friends": _friend_list(user)})
        return

    if t == "CHAT":
        to = str(data.get("to", "")).strip()
        text = str(data.get("text", ""))[:8000]
        if not text:
            return
        if not _is_friend(user, to):
            await ws.send_json({"type": "ERROR", "detail": "请先加对方为好友"})
            return
        con = _db()
        try:
            con.execute(
                "INSERT INTO messages(a,b,text,ts,unread) VALUES(?,?,?,?,1)",
                (user, to, text, time.time()))
            con.commit()
        finally:
            con.close()
        await push(to, {"type": "CHAT", "from": user, "text": text})
        await ws.send_json({"type": "CHAT_OK"})
        return

    if t == "AI_CHAT":
        text = str(data.get("text", ""))[:8000]
        if not config.LLM_API_KEY:
            await ws.send_json({"type": "ERROR", "detail": "服务端尚未配置 API Key"})
            return
        sess = AI_SESSIONS.setdefault(user, ChatSession())
        try:
            reply = await asyncio.to_thread(sess.send, text)
            await ws.send_json({"type": "AI_REPLY", "text": reply})
        except Exception as e:
            await ws.send_json({"type": "ERROR", "detail": f"AI 请求失败：{e}"})
        return

    if t in ("CALL", "OFFER", "ANSWER", "ICE", "HANGUP", "CALL_ACCEPT", "CALL_REJECT"):
        to = str(data.get("to", "")).strip()
        if to and _is_friend(user, to):
            out = {"type": t, "from": user}
            for k in ("sdp", "candidate"):
                if k in data:
                    out[k] = data[k]
            await push(to, out)
        elif t != "HANGUP":
            await ws.send_json({"type": "ERROR", "detail": "对方不是你的好友"})
        return

    await ws.send_json({"type": "ERROR", "detail": "未知操作"})


async def ws_handler(request):
    token = request.query.get("token", "")
    user = SESSIONS.get(token)
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    if not user:
        await ws.send_json({"type": "ERROR", "detail": "登录已失效，请重新登录"})
        await ws.close()
        return ws

    old = CONNS.get(user)
    if old is not None and old is not ws and not old.closed:
        await old.close()
    CONNS[user] = ws
    await ws.send_json({"type": "READY", "user": user})

    con = _db()
    try:
        rows = con.execute(
            "SELECT id,a,text FROM messages WHERE b=? AND unread=1 ORDER BY id",
            (user,)).fetchall()
        for mid, sender, text in rows:
            await ws.send_json({"type": "CHAT", "from": sender, "text": text})
        if rows:
            con.execute("UPDATE messages SET unread=0 WHERE b=?", (user,))
            con.commit()
    finally:
        con.close()

    async for msg in ws:
        if msg.type == WSMsgType.TEXT:
            try:
                data = msg.json()
                if isinstance(data, dict):
                    await _handle(user, data, ws)
            except Exception as e:
                await ws.send_json({"type": "ERROR", "detail": str(e)})
        elif msg.type == WSMsgType.ERROR:
            break

    if CONNS.get(user) is ws:
        CONNS.pop(user, None)
    return ws


def make_app():
    init_db()
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_post("/api/register", api_register)
    app.router.add_post("/api/login", api_login)
    app.router.add_get("/ws", ws_handler)
    return app


def main():
    cert, key = ensure_cert()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    print(f"网页版已启动：https://localhost:{PORT}", flush=True)
    try:
        ip = socket.gethostbyname(socket.gethostname())
        print(f"局域网访问：https://{ip}:{PORT}", flush=True)
    except Exception:
        pass
    print("手机浏览器首次访问请信任证书；关闭请按 Ctrl+C。", flush=True)
    web.run_app(make_app(), host="0.0.0.0", port=PORT, ssl_context=ctx,
                print=None)


if __name__ == "__main__":
    main()
