"""微信式账号 IM：注册 / 登录 / 好友 / 视频连线。

- 纯标准库 + SQLite，服务端一台机器运行，客户端用账号密码连接。
- 密码只存 PBKDF2-HMAC-SHA256 摘要 + 随机盐，不存明文。
- 消息用 JSON + 长度前缀帧传输；视频帧走 base64 JPEG。
- 两人建立呼叫后，服务端只在双方之间转发文字和画面。

启动服务端：
    python im.py --server --host 0.0.0.0 --port 9001
"""
import argparse
import base64
import hashlib
import json
import os
import queue
import secrets
import socket
import socketserver
import sqlite3
import struct
import threading
import time

MAGIC = b"IM01"
HEADER = struct.Struct("!4sI")
TIMEOUT = 1.0
ITERATIONS = 120000
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.join(HERE, "im_server.db")


def _recv_exact(sock, size):
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _send_json(sock, obj):
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    sock.sendall(HEADER.pack(MAGIC, len(data)) + data)


def _recv_json(sock):
    raw = _recv_exact(sock, HEADER.size)
    if raw is None:
        return None
    magic, length = HEADER.unpack(raw)
    if magic != MAGIC or length > 32 * 1024 * 1024:
        return None
    body = _recv_exact(sock, length)
    if body is None:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except Exception:
        return None


def new_salt():
    return secrets.token_hex(16)


def password_hash(password, salt_hex):
    try:
        raw = bytes.fromhex(salt_hex)
    except ValueError:
        raw = b""
    return hashlib.pbkdf2_hmac(
        "sha256", (password or "").encode("utf-8"), raw, ITERATIONS).hex()


class IMServer:
    """账号服务器：SQLite 持久化 + TCP 信令/消息转发。"""

    def __init__(self, host="0.0.0.0", port=9001, db_path=DEFAULT_DB):
        self.host = host
        self.port = port
        self.db_path = db_path
        self.server = None
        self.thread = None
        self.lock = threading.RLock()
        self.online = {}       # username -> handler
        self.tokens = {}       # token -> username
        self.pairs = {}        # username -> 对方 username（已接通）
        self.calls = {}        # 被叫 -> 主叫（待接听）
        self._init_db()

    def _init_db(self):
        con = sqlite3.connect(self.db_path)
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
                """
            )
            con.commit()
        finally:
            con.close()

    def start(self):
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def setup(self):
                self.request.settimeout(TIMEOUT)
                self.user = None
                self.token = None

            def reply(self, type_, req_id=None, ok=True, **kw):
                msg = {"type": type_, "ok": ok, **kw}
                if req_id is not None:
                    msg["req_id"] = req_id
                try:
                    _send_json(self.request, msg)
                except OSError:
                    pass

            def push_to(self, username, msg):
                with outer.lock:
                    h = outer.online.get(username)
                if h is None:
                    return False
                try:
                    _send_json(h.request, msg)
                    return True
                except OSError:
                    return False

            def handle(self):
                while True:
                    msg = _recv_json(self.request)
                    if msg is None:
                        break
                    try:
                        self.dispatch(msg)
                    except Exception as e:
                        self.reply("ERROR", msg.get("req_id"), False,
                                   detail=str(e))

            def dispatch(self, msg):
                t = msg.get("type")
                rid = msg.get("req_id")

                if t == "REGISTER":
                    name = str(msg.get("user", "")).strip()
                    salt = str(msg.get("salt", ""))
                    ph = str(msg.get("pass_hash", ""))
                    if not name or not salt or not ph:
                        return self.reply("ERROR", rid, False, detail="参数不完整")
                    if len(name) > 24:
                        return self.reply("ERROR", rid, False, detail="用户名过长")
                    con = sqlite3.connect(outer.db_path)
                    try:
                        con.execute("INSERT INTO users(username,salt,pass_hash,created_at) "
                                    "VALUES(?,?,?,?)", (name, salt, ph, time.time()))
                        con.commit()
                    except sqlite3.IntegrityError:
                        return self.reply("ERROR", rid, False, detail="用户名已存在")
                    finally:
                        con.close()
                    return self.reply("REGISTER_OK", rid)

                if t == "GET_SALT":
                    name = str(msg.get("user", "")).strip()
                    con = sqlite3.connect(outer.db_path)
                    try:
                        row = con.execute(
                            "SELECT salt FROM users WHERE username=?", (name,)
                        ).fetchone()
                    finally:
                        con.close()
                    if row is None:
                        return self.reply("ERROR", rid, False, detail="用户不存在")
                    return self.reply("SALT", rid, salt=row[0])

                if t == "LOGIN":
                    name = str(msg.get("user", "")).strip()
                    ph = str(msg.get("pass_hash", ""))
                    con = sqlite3.connect(outer.db_path)
                    try:
                        row = con.execute(
                            "SELECT pass_hash FROM users WHERE username=?", (name,)
                        ).fetchone()
                    finally:
                        con.close()
                    if row is None or row[0] != ph:
                        return self.reply("ERROR", rid, False, detail="用户名或密码错误")
                    token = secrets.token_hex(16)
                    with outer.lock:
                        # 同一账号只允许一处在线，新登录顶掉旧的
                        old = outer.online.get(name)
                        if old is not None and old is not self:
                            outer.tokens = {k: v for k, v in outer.tokens.items()
                                            if v != name}
                            try:
                                _send_json(old.request, {
                                    "type": "KICKED", "detail": "账号在别处登录"})
                            except OSError:
                                pass
                        outer.online[name] = self
                        outer.tokens[token] = name
                    self.user = name
                    self.token = token
                    return self.reply("LOGIN_OK", rid, token=token,
                                      friends=self._friend_list(),
                                      online=self._online_list())

                if t == "LOGOUT":
                    self._logout()
                    return self.reply("LOGOUT_OK", rid)

                if self.user is None:
                    return self.reply("ERROR", rid, False, detail="请先登录")

                if t == "ADD_FRIEND":
                    target = str(msg.get("target", "")).strip()
                    if not target or target == self.user:
                        return self.reply("ERROR", rid, False, detail="用户名无效")
                    con = sqlite3.connect(outer.db_path)
                    try:
                        exists = con.execute(
                            "SELECT 1 FROM users WHERE username=?", (target,)).fetchone()
                        if not exists:
                            return self.reply("ERROR", rid, False, detail="对方账号不存在")
                        row = con.execute(
                            "SELECT status FROM friends WHERE a=? AND b=?",
                            (self.user, target)).fetchone()
                        if row and row[0] == "accepted":
                            return self.reply("ERROR", rid, False, detail="已经是好友")
                        con.execute(
                            "INSERT OR REPLACE INTO friends(a,b,status) VALUES(?,?,'pending')",
                            (self.user, target))
                        con.commit()
                    finally:
                        con.close()
                    self.push_to(target, {"type": "FRIEND_REQUEST", "from": self.user})
                    return self.reply("ADD_FRIEND_OK", rid, detail="好友申请已发送")

                if t == "ACCEPT_FRIEND":
                    who = str(msg.get("from", "")).strip()
                    con = sqlite3.connect(outer.db_path)
                    try:
                        row = con.execute(
                            "SELECT status FROM friends WHERE a=? AND b=?",
                            (who, self.user)).fetchone()
                        if row is None:
                            return self.reply("ERROR", rid, False, detail="没有该申请")
                        con.execute(
                            "INSERT OR REPLACE INTO friends(a,b,status) VALUES(?,?,'accepted')",
                            (who, self.user))
                        con.execute(
                            "INSERT OR REPLACE INTO friends(a,b,status) VALUES(?,?,'accepted')",
                            (self.user, who))
                        con.commit()
                    finally:
                        con.close()
                    self.push_to(who, {"type": "FRIEND_ACCEPTED", "from": self.user})
                    return self.reply("ACCEPT_FRIEND_OK", rid, detail="已添加为好友")

                if t == "LIST_FRIENDS":
                    return self.reply("FRIENDS", rid, friends=self._friend_list(),
                                      online=self._online_list())

                if t == "LIST_USERS":
                    keyword = str(msg.get("keyword", "")).strip().lower()
                    con = sqlite3.connect(outer.db_path)
                    try:
                        rows = con.execute(
                            "SELECT username FROM users ORDER BY username").fetchall()
                        friends = {f["name"] for f in self._friend_list()}
                    finally:
                        con.close()
                    with outer.lock:
                        users = [{"name": r[0],
                                  "online": r[0] in outer.online,
                                  "friend": r[0] in friends or r[0] == self.user}
                                 for r in rows
                                 if not keyword or keyword in r[0].lower()]
                    return self.reply("USERS", rid, users=users)

                if t == "CALL":
                    target = str(msg.get("target", "")).strip()
                    if not self._is_friend(target):
                        return self.reply("ERROR", rid, False, detail="对方不是你的好友")
                    with outer.lock:
                        if target not in outer.online:
                            return self.reply("ERROR", rid, False, detail="对方不在线")
                        if target in outer.calls or target in outer.pairs or self.user in outer.pairs:
                            return self.reply("ERROR", rid, False, detail="对方正忙")
                        outer.calls[target] = self.user
                    self.push_to(target, {"type": "CALL", "from": self.user})
                    return self.reply("CALL_SENT", rid, detail="已呼叫，等待对方接听")

                if t == "CALL_ACCEPT":
                    who = str(msg.get("from", "")).strip()
                    with outer.lock:
                        if outer.calls.get(self.user) != who:
                            return self.reply("ERROR", rid, False, detail="呼叫已失效")
                        outer.calls.pop(self.user, None)
                        outer.pairs[self.user] = who
                        outer.pairs[who] = self.user
                    self.push_to(who, {"type": "CALL_ACCEPTED", "from": self.user})
                    return self.reply("CALL_ACCEPT_OK", rid, peer=who)

                if t == "CALL_REJECT":
                    who = str(msg.get("from", "")).strip()
                    with outer.lock:
                        if outer.calls.get(self.user) == who:
                            outer.calls.pop(self.user, None)
                    self.push_to(who, {"type": "CALL_REJECTED", "from": self.user})
                    return self.reply("CALL_REJECT_OK", rid)

                if t == "HANGUP":
                    self._hangup()
                    return self.reply("HANGUP_OK", rid)

                if t == "CHAT":
                    with outer.lock:
                        peer = outer.pairs.get(self.user)
                    if peer:
                        target = peer
                    else:
                        # 不在通话中也可以给好友发消息（微信式离线留言）
                        target = str(msg.get("to", "")).strip()
                        if not target or not self._is_friend(target):
                            return self.reply(
                                "ERROR", rid, False,
                                detail="请先呼叫对方，或在通讯录选择好友发消息")
                    self.push_to(target, {"type": "CHAT", "from": self.user,
                                          "text": str(msg.get("text", ""))[:8000]})
                    return self.reply("CHAT_OK", rid)

                if t == "VIDEO":
                    with outer.lock:
                        peer = outer.pairs.get(self.user)
                    if not peer:
                        return self.reply("ERROR", rid, False, detail="尚未接通")
                    data = str(msg.get("jpeg", ""))[:2 * 1024 * 1024]
                    self.push_to(peer, {"type": "VIDEO", "from": self.user,
                                        "jpeg": data})
                    return self.reply("VIDEO_OK", rid)

                return self.reply("ERROR", rid, False, detail="未知操作")

            def _friend_list(self):
                con = sqlite3.connect(outer.db_path)
                try:
                    rows = con.execute(
                        "SELECT b FROM friends WHERE a=? AND status='accepted' "
                        "UNION SELECT a FROM friends WHERE b=? AND status='accepted' "
                        "ORDER BY 1", (self.user, self.user)).fetchall()
                finally:
                    con.close()
                with outer.lock:
                    return [{"name": r[0], "online": r[0] in outer.online}
                            for r in rows]

            def _online_list(self):
                with outer.lock:
                    return list(outer.online.keys())

            def _is_friend(self, who):
                con = sqlite3.connect(outer.db_path)
                try:
                    return con.execute(
                        "SELECT 1 FROM friends WHERE a=? AND b=? AND status='accepted'",
                        (self.user, who)).fetchone() is not None
                finally:
                    con.close()

            def _hangup(self):
                with outer.lock:
                    peer = outer.pairs.pop(self.user, None)
                    if peer:
                        outer.pairs.pop(peer, None)
                    for k, v in list(outer.calls.items()):
                        if v == self.user or k == self.user:
                            outer.calls.pop(k, None)
                if peer:
                    self.push_to(peer, {"type": "HANGUP", "from": self.user})

            def _logout(self):
                self._hangup()
                with outer.lock:
                    if self.user:
                        outer.online.pop(self.user, None)
                    if self.token:
                        outer.tokens.pop(self.token, None)
                self.user = None
                self.token = None

            def finish(self):
                self._logout()

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.server = Server((self.host, self.port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True, name="im-server")
        self.thread.start()
        return self

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        self.thread = None


class IMClient:
    """账号客户端：同步请求 + 异步事件回调。"""

    def __init__(self, host="127.0.0.1", port=9001, on_event=None):
        self.host = host
        self.port = int(port)
        self.on_event = on_event or (lambda msg: None)
        self.sock = None
        self.user = ""
        self.token = ""
        self.peer_name = ""      # 当前接通的好友
        self.connected = False
        self.stop_flag = threading.Event()
        self.pending = {}        # req_id -> {"event": Event, "msg": ...}
        self.seq = 0
        self.seq_lock = threading.Lock()
        self.recv_thread = None
        self.out_q = queue.Queue(maxsize=2)

    def connect(self, timeout=5):
        self.stop_flag.clear()
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self.sock.settimeout(TIMEOUT)
        self.connected = True
        self.recv_thread = threading.Thread(target=self._recv_loop, daemon=True,
                                            name="im-recv")
        self.recv_thread.start()
        return self

    def request(self, type_, timeout=6, **kw):
        with self.seq_lock:
            self.seq += 1
            rid = self.seq
        slot = {"event": threading.Event(), "msg": None}
        self.pending[rid] = slot
        try:
            _send_json(self.sock, {"type": type_, "req_id": rid, **kw})
        except OSError as e:
            self.pending.pop(rid, None)
            raise ConnectionError(f"发送失败：{e}")
        if not slot["event"].wait(timeout):
            self.pending.pop(rid, None)
            raise TimeoutError("服务器响应超时")
        msg = self.pending.pop(rid, None)
        msg = msg["msg"] if msg else None
        if msg is None:
            raise ConnectionError("连接已断开")
        return msg

    def get_salt(self, user):
        return self.request("GET_SALT", user=user)

    def register(self, user, password):
        salt = new_salt()
        return self.request("REGISTER", user=user, salt=salt,
                            pass_hash=password_hash(password, salt))

    def login(self, user, password):
        r = self.request("GET_SALT", user=user)
        if not r.get("ok"):
            return r
        r = self.request("LOGIN", user=user,
                         pass_hash=password_hash(password, r.get("salt", "")))
        if r.get("ok"):
            self.user = user
            self.token = r.get("token", "")
        return r

    def add_friend(self, target):
        return self.request("ADD_FRIEND", target=target)

    def accept_friend(self, who):
        return self.request("ACCEPT_FRIEND", **{"from": who})

    def list_friends(self):
        return self.request("LIST_FRIENDS")

    def list_users(self, keyword=""):
        return self.request("LIST_USERS", keyword=keyword)

    def call(self, target):
        return self.request("CALL", target=target)

    def call_accept(self, who):
        r = self.request("CALL_ACCEPT", **{"from": who})
        if r.get("ok"):
            self.peer_name = r.get("peer", who)
        return r

    def call_reject(self, who):
        return self.request("CALL_REJECT", **{"from": who})

    def hangup(self):
        r = self.request("HANGUP")
        self.peer_name = ""
        return r

    def send_chat(self, text, to=""):
        return self.request("CHAT", text=text, to=to, timeout=3)

    def send_video(self, jpeg_bytes):
        data = base64.b64encode(jpeg_bytes).decode("ascii")
        return self.request("VIDEO", jpeg=data, timeout=3)

    def _recv_loop(self):
        while not self.stop_flag.is_set() and self.connected:
            try:
                msg = _recv_json(self.sock)
            except (OSError, socket.timeout):
                continue
            if msg is None:
                break
            rid = msg.get("req_id")
            if rid is not None and rid in self.pending:
                slot = self.pending[rid]
                slot["msg"] = msg
                slot["event"].set()
                continue
            t = msg.get("type")
            if t == "CALL_ACCEPTED":
                self.peer_name = msg.get("from", "")
            elif t in ("HANGUP", "CALL_REJECTED"):
                self.peer_name = ""
            elif t == "KICKED":
                self.connected = False
                self.user = ""
                self.peer_name = ""
            try:
                self.on_event(msg)
            except Exception:
                pass
        if self.connected:
            self.connected = False
            self.peer_name = ""
            try:
                self.on_event({"type": "DISCONNECTED"})
            except Exception:
                pass

    def close(self):
        self.connected = False
        self.stop_flag.set()
        try:
            if self.sock is not None:
                self.sock.shutdown(socket.SHUT_RDWR)
                self.sock.close()
        except OSError:
            pass
        self.sock = None
        for slot in self.pending.values():
            slot["event"].set()
        self.pending.clear()


def main():
    ap = argparse.ArgumentParser(description="视频聊天 - 账号服务器")
    ap.add_argument("--server", action="store_true", help="启动账号服务")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=9001)
    ap.add_argument("--db", default=DEFAULT_DB)
    args = ap.parse_args()
    if not args.server:
        ap.print_help()
        return
    srv = IMServer(args.host, args.port, args.db).start()
    print(f"账号服务已启动：{args.host}:{args.port}（Ctrl+C 停止）", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        srv.stop()
        print("账号服务已停止。")


if __name__ == "__main__":
    main()
