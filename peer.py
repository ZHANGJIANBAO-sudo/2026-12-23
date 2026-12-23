"""好友连线：轻量 TCP 房间中继 + 客户端。

设计目标：
- 不依赖摄像头、不依赖大模型，单独一条通道。
- 一台机器运行中继服务（局域网或公网），双方填同一个房间号即可互传文字和视频。
- 视频用 JPEG 帧传输，纯标准库实现，无需安装额外依赖。

用法：
    python peer.py --server --host 0.0.0.0 --port 9000
"""
import argparse
import json
import queue
import socket
import socketserver
import struct
import threading
import time

MAGIC = b"VC01"
HEADER = struct.Struct("!4sI")  # magic(4) + payload length(4)
RECV_TIMEOUT = 1.0


def _recv_exact(sock, size):
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _send_msg(sock, payload):
    """长度前缀帧：避免 TCP 粘包。"""
    sock.sendall(HEADER.pack(MAGIC, len(payload)) + payload)


def _recv_msg(sock):
    raw = _recv_exact(sock, HEADER.size)
    if raw is None:
        return None
    magic, length = HEADER.unpack(raw)
    if magic != MAGIC or length > 16 * 1024 * 1024:
        return None
    return _recv_exact(sock, length)


def _wrap_relay(name, payload):
    """中继转发格式：R + 名字长度(1字节) + 名字 + 原始 payload。"""
    nb = name.encode("utf-8", "replace")[:255]
    return b"R:" + bytes([len(nb)]) + nb + payload


def _unwrap_relay(payload):
    if not payload.startswith(b"R:") or len(payload) < 3:
        return None, None
    n = payload[2]
    if len(payload) < 3 + n:
        return None, None
    return payload[3:3 + n].decode("utf-8", "replace"), payload[3 + n:]


class RelayServer:
    """TCP 房间中继。同一房间的客户端互相转发消息。"""

    def __init__(self, host="0.0.0.0", port=9000):
        self.host = host
        self.port = port
        self.server = None
        self.thread = None
        self.lock = threading.Lock()
        self.rooms = {}   # room -> set of handler
        self.clients = 0

    def start(self):
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def setup(self):
                self.request.settimeout(RECV_TIMEOUT)
                self.room = ""
                self.name = "匿名"

            def handle(self):
                hello = _recv_msg(self.request)
                if not hello or not hello.startswith(b"HELLO:"):
                    return
                try:
                    info = json.loads(hello[6:].decode("utf-8"))
                except Exception:
                    return
                self.room = str(info.get("room", "default"))[:64]
                self.name = str(info.get("name", "匿名"))[:32] or "匿名"

                with outer.lock:
                    members = outer.rooms.setdefault(self.room, set())
                    others = [m for m in members if m is not self]
                    names = [m.name for m in others]
                    members.add(self)
                    outer.clients += 1
                try:
                    _send_msg(self.request, b"OK:" + json.dumps(
                        {"peers": names, "count": len(names)},
                        ensure_ascii=False).encode("utf-8"))
                except OSError:
                    return
                outer._broadcast(self, b"SYS:" +
                                 f"{self.name} 加入了房间".encode("utf-8"))

                while True:
                    payload = _recv_msg(self.request)
                    if payload is None:
                        break
                    if not payload:
                        continue
                    outer._broadcast(self, _wrap_relay(self.name, payload))

            def finish(self):
                with outer.lock:
                    members = outer.rooms.get(self.room)
                    if members and self in members:
                        members.discard(self)
                        if not members:
                            outer.rooms.pop(self.room, None)
                outer._broadcast(self, b"SYS:" +
                                 f"{self.name} 离开了房间".encode("utf-8"))

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.server = Server((self.host, self.port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True, name="relay-server")
        self.thread.start()
        return self

    def _broadcast(self, sender, payload):
        with self.lock:
            members = list(self.rooms.get(sender.room, ()))
        for m in members:
            if m is sender:
                continue
            try:
                _send_msg(m.request, payload)
            except OSError:
                pass

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        self.thread = None


class PeerClient:
    """连到中继房间的客户端。回调都在接收线程里触发，GUI 需用 after 转发到主线程。"""

    def __init__(self, host, port, room, name,
                 on_text=None, on_frame=None, on_status=None):
        self.host = host
        self.port = int(port)
        self.room = room
        self.name = name
        self.on_text = on_text or (lambda who, text: None)
        self.on_frame = on_frame or (lambda who, jpeg: None)
        self.on_status = on_status or (lambda msg: None)
        self.sock = None
        self.recv_thread = None
        self.send_thread = None
        self.out_q = queue.Queue(maxsize=2)   # 视频帧只保留最新的，保证低延迟
        self.connected = False
        self.stop_flag = threading.Event()
        self.peers = []

    def connect(self, timeout=5):
        self.stop_flag.clear()
        sock = socket.create_connection((self.host, self.port), timeout=timeout)
        sock.settimeout(RECV_TIMEOUT)
        hello = b"HELLO:" + json.dumps(
            {"room": self.room, "name": self.name},
            ensure_ascii=False).encode("utf-8")
        _send_msg(sock, hello)
        self.sock = sock
        self.connected = True
        self.recv_thread = threading.Thread(target=self._recv_loop, daemon=True,
                                            name="peer-recv")
        self.send_thread = threading.Thread(target=self._send_loop, daemon=True,
                                            name="peer-send")
        self.recv_thread.start()
        self.send_thread.start()
        return self

    def send_text(self, text):
        if not self.connected:
            return False
        payload = b"TXT:" + (text or "").encode("utf-8")
        try:
            self.out_q.put_nowait(payload)
            return True
        except queue.Full:
            # 文字不能被丢，腾出最旧的一帧视频给文字让路
            try:
                self.out_q.get_nowait()
            except queue.Empty:
                pass
            try:
                self.out_q.put_nowait(payload)
                return True
            except queue.Full:
                return False

    def send_frame(self, jpeg_bytes):
        """jpeg_bytes 为已编码的 JPEG 数据；队列满就丢旧帧。"""
        if not self.connected or not jpeg_bytes:
            return False
        payload = b"VID:" + jpeg_bytes
        try:
            self.out_q.put_nowait(payload)
        except queue.Full:
            try:
                self.out_q.get_nowait()
            except queue.Empty:
                pass
            try:
                self.out_q.put_nowait(payload)
            except queue.Full:
                return False
        return True

    def _send_loop(self):
        while not self.stop_flag.is_set() and self.connected:
            try:
                payload = self.out_q.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                _send_msg(self.sock, payload)
            except OSError:
                break
        if self.connected:
            self._notify_lost()

    def _recv_loop(self):
        while not self.stop_flag.is_set() and self.connected:
            try:
                payload = _recv_msg(self.sock)
            except (OSError, socket.timeout):
                continue
            if payload is None:
                break
            if payload.startswith(b"OK:"):
                try:
                    info = json.loads(payload[3:].decode("utf-8"))
                    self.peers = info.get("peers", [])
                except Exception:
                    self.peers = []
                self.on_status(f"已连接房间「{self.room}」，当前对方 {len(self.peers)} 人")
            elif payload.startswith(b"SYS:"):
                self.on_status(payload[4:].decode("utf-8", "replace"))
            elif payload.startswith(b"R:"):
                who, inner = _unwrap_relay(payload)
                if inner is None:
                    continue
                if inner.startswith(b"TXT:"):
                    self.on_text(who, inner[4:].decode("utf-8", "replace"))
                elif inner.startswith(b"VID:"):
                    self.on_frame(who, inner[4:])
        if self.connected:
            self._notify_lost()

    def _notify_lost(self):
        if not self.connected:
            return
        self.connected = False
        self.on_status("与好友的连接已断开")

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


def main():
    ap = argparse.ArgumentParser(description="视频聊天 - 好友连线中继服务")
    ap.add_argument("--server", action="store_true", help="启动中继服务")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=9000)
    args = ap.parse_args()
    if not args.server:
        ap.print_help()
        return
    srv = RelayServer(args.host, args.port).start()
    print(f"好友连线中继已启动：{args.host}:{args.port}（Ctrl+C 停止）", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        srv.stop()
        print("中继服务已停止。")


if __name__ == "__main__":
    main()
