import webview
import os
import sys
import json
import time
import struct
import socket
import threading
import random


def res_path(rel_path):
    if hasattr(sys, "_MEIPASS"):
        base = sys._MEIPASS
    else:
        base = os.path.abspath(".")
    return os.path.join(base, rel_path)


# ===== 局域网联机网络层 =====
DISCOVER_PORT = 47777
BROADCAST_ADDR = '255.255.255.255'
PROTO = 'HF'

class NetHub:
    """联机中枢：UDP 发现 + TCP 对战通道"""

    def __init__(self, api):
        self.api = api                 # 回调前端的事件对象
        self.alive = True
        self.udp_sock = None
        self.server = None
        self.server_port = 0
        self.conn = None               # 当前 TCP 连接
        self.peer_ip = None
        self.my_ip = None
        self.search_seq = random.randint(1000, 9999)

    # ---------- 工具 ----------
    @staticmethod
    def get_ip():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(('8.8.8.8', 80))
            return s.getsockname()[0]
        except Exception:
            return '127.0.0.1'
        finally:
            s.close()

    def emit(self, event, data=None):
        """发送事件给前端 JS（通过 window.dispatchEvent）"""
        try:
            self.api.emit(event, data)
        except Exception:
            pass

    # ---------- 开放方功能 ----------
    def host(self, room):
        """开启 UDP 发现监听 + TCP 服务，返回 {ip, port}"""
        self.my_ip = self.get_ip()
        # UDP 发现监听
        try:
            self.udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            self.udp_sock.bind(('', DISCOVER_PORT))
            self.udp_sock.settimeout(0.3)
        except OSError:
            pass
        if self.udp_sock:
            threading.Thread(target=self._udp_loop, args=(room,), daemon=True).start()
        # TCP 服务
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind((self.my_ip, 0))
        self.server.listen(1)
        self.server_port = self.server.getsockname()[1]
        threading.Thread(target=self._accept_loop, daemon=True).start()
        return {'ip': self.my_ip, 'port': self.server_port}

    def _udp_loop(self, room):
        while self.alive and self.udp_sock:
            try:
                data, addr = self.udp_sock.recvfrom(2048)
                msg = data.decode('utf-8', 'ignore')
                if msg.startswith(f'{PROTO}|SCAN'):
                    seq = msg.split('|')[2]
                    reply = f'{PROTO}|FOUND|{seq}|{room}|{self.my_ip}|{self.server_port}'
                    self.udp_sock.sendto(reply.encode('utf-8'), addr)
            except socket.timeout:
                continue
            except Exception:
                if not self.alive:
                    break

    def _accept_loop(self):
        while self.alive and self.server:
            try:
                conn, addr = self.server.accept()
                if self.conn is not None:
                    conn.close()
                    continue
                self.conn = conn
                self.peer_ip = addr[0]
                threading.Thread(target=self._recv_loop, args=(conn,), daemon=True).start()
                self.emit('peer_connected', self.peer_ip)
            except Exception:
                break

    # ---------- 扫描方功能 ----------
    def scan(self, timeout=2.5):
        results = []
        try:
            self.udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            self.udp_sock.settimeout(0.3)
            self.udp_sock.bind(('', 0))
            seq = self.search_seq
            end = time.time() + timeout
            while time.time() < end:
                try:
                    self.udp_sock.sendto(f'{PROTO}|SCAN|{seq}'.encode('utf-8'), (BROADCAST_ADDR, DISCOVER_PORT))
                except Exception:
                    break
                deadline = min(time.time() + 0.4, end)
                while time.time() < deadline:
                    try:
                        self.udp_sock.settimeout(deadline - time.time())
                        data, addr = self.udp_sock.recvfrom(2048)
                        msg = data.decode('utf-8', 'ignore')
                        parts = msg.split('|')
                        if len(parts) >= 6 and parts[1] == 'FOUND' and parts[2] == str(seq):
                            results.append({'ip': parts[4], 'port': int(parts[5]), 'room': parts[3]})
                    except socket.timeout:
                        break
                    except Exception:
                        break
            self.udp_sock.close()
            self.udp_sock = None
        except Exception:
            pass
        # 去重
        seen = set()
        out = []
        for r in results:
            if r['ip'] not in seen:
                seen.add(r['ip'])
                out.append(r)
        return out

    # ---------- 连接 ----------
    def join(self, ip, port):
        try:
            conn = socket.create_connection((ip, int(port)), timeout=5)
            self.conn = conn
            self.peer_ip = ip
            threading.Thread(target=self._recv_loop, args=(conn,), daemon=True).start()
            return True
        except Exception:
            return False

    # ---------- 消息 ----------
    def send(self, obj):
        if not self.conn:
            return False
        try:
            data = json.dumps(obj, ensure_ascii=False)
            self.conn.sendall(struct.pack('>I', len(data)) + data.encode('utf-8'))
            return True
        except Exception:
            return False

    def _recv_loop(self, conn):
        buf = b''
        while self.alive:
            try:
                if len(buf) < 4:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    continue
                ln = struct.unpack('>I', buf[:4])[0]
                while len(buf) < 4 + ln:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                if len(buf) < 4 + ln:
                    break
                msg = json.loads(buf[4:4+ln].decode('utf-8'))
                buf = buf[4+ln:]
                self.emit('remote_msg', msg)
            except Exception:
                break
        try:
            conn.close()
        except Exception:
            pass
        self.conn = None
        self.emit('peer_left')

    def stop(self):
        self.alive = False
        for s in (self.udp_sock, self.server, self.conn):
            try:
                if s:
                    s.close()
            except Exception:
                pass
        self.udp_sock = None
        self.server = None
        self.conn = None


class Api:
    """pywebview js_api：前端 JS 调用"""

    def __init__(self, hub):
        self.hub = hub

    def emit(self, event, data):
        """把网络事件推送到前端 JS"""
        payload = json.dumps(data, ensure_ascii=False) if data is not None else 'null'
        js = f"window.dispatchEvent(new CustomEvent('{event}',{{detail:{payload}}}));"
        try:
            window.evaluate_js(js)
        except Exception:
            pass

    # ---- JS → Python ----
    def host(self, room):
        return json.dumps(self.hub.host(room), ensure_ascii=False)

    def scan(self):
        return json.dumps(self.hub.scan(), ensure_ascii=False)

    def join(self, ip, port):
        return json.dumps({'ok': self.hub.join(ip, port)}, ensure_ascii=False)

    def send(self, msg):
        try:
            self.hub.send(json.loads(msg))
        except Exception:
            pass
        return 'ok'

    def close(self):
        self.hub.stop()
        return 'ok'


# ===== 主程序 =====
hub = NetHub(None)
api = Api(hub)
hub.api = api

html_path = res_path("index.html")
url = f"file:///{html_path.replace(os.sep, '/')}"

window = webview.create_window(
    title="哈福杀",
    url=url,
    width=1020,
    height=720,
    resizable=False,
    fullscreen=True,
    js_api=api,
)

webview.start()