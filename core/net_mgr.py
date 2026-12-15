"""TCP / UDP 连接管理。

与 SerialManager 暴露同样的 open/close/write/status 契约，所以上层命令表几乎不用改：
send / query / 脚本解析 / 帧缓冲全部复用。

三种模式：
    tcp-c  客户端，主动连远端
    tcp-s  服务端，监听本地端口，可接受多个客户端
    udp    绑定本地端口，记住最近一个对端用于回发
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Callable

from .frames import FramingPolicy

GAP_DEFAULT_MS = 30


def local_ipv4_addresses() -> list[str]:
    """本机 IPv4 列表，用来给远端 IP 下拉做候选（不需要 psutil）。"""
    ips: list[str] = []

    def add(ip: str) -> None:
        if ip and not ip.startswith("0.") and ip != "255.255.255.255" and ip not in ips:
            ips.append(ip)

    add("127.0.0.1")
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            add(ip)
    except OSError:
        pass
    # UDP connect 不真正发包，只用来找默认出口网卡地址
    for probe in ("8.8.8.8", "114.114.114.114"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect((probe, 80))
                add(s.getsockname()[0])
            finally:
                s.close()
        except OSError:
            continue
    return ips


class _Peer:
    """一条 TCP 连接（含自己的断帧策略）。

    生命周期：持有自己的 socket 引用和 generation，退出时通过 on_closed
    回调通知 NetManager 按对象身份注销——这样同地址的新连接不会被旧
    Peer 的延迟退出误删。alive 标志供 write() 在发送前判断连接是否还活着。
    """

    def __init__(self, sock: socket.socket, addr: tuple, gap_ms: int,
                 on_frame: Callable[[bytes, str], None],
                 on_event: Callable[[dict], None], rules: list | None = None,
                 on_closed: Callable[["_Peer"], None] | None = None,
                 generation: int = 0) -> None:
        self.sock = sock
        self.addr = addr
        self.key = f"{addr[0]}:{addr[1]}"
        self.on_frame = on_frame
        self.on_event = on_event
        self.on_closed = on_closed
        self.generation = generation
        self.alive = True

        def on_drop(reason: str, nbytes: int) -> None:
            on_event({"type": "framing_drop", "reason": reason,
                      "bytes": nbytes, "link": f"net:{self.key}"})
        self.policy = FramingPolicy(gap_ms=gap_ms, rules=rules, on_drop=on_drop)
        self.last_active = time.time()
        self.thread = threading.Thread(target=self._loop, name=f"net-{self.key}", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _loop(self) -> None:
        try:
            while True:
                try:
                    chunk = self.sock.recv(4096)
                except socket.timeout:
                    # 超时只代表这段没数据，不代表断开；此时才该检查是否该断帧
                    if self.policy.ready():
                        frame = self.policy.pop()
                        if frame:
                            self.on_frame(frame, self.key)
                    continue
                except OSError:
                    break
                if chunk == b"":
                    break  # 对端正常关闭
                self.last_active = time.time()
                self.policy.feed(chunk)
                if self.policy.ready():
                    frame = self.policy.pop()
                    if frame:
                        self.on_frame(frame, self.key)
            frame = self.policy.pop()
            if frame:
                self.on_frame(frame, self.key)
        finally:
            # 无论正常断开还是异常退出，都要置 alive=False 并通知注销。
            self.alive = False
            self.on_event({"type": "net", "state": "peer_closed", "peer": self.key})
            if self.on_closed is not None:
                self.on_closed(self)          # NetManager 按对象身份删除
            try:
                self.sock.close()
            except OSError:
                pass

    def write(self, data: bytes) -> int:
        if not self.alive:
            raise ConnectionError(f"连接 {self.key} 已断开")
        self.sock.sendall(data)
        return len(data)

    def close(self) -> None:
        """主动关闭：先置 alive=False，再 shutdown 唤醒阻塞中的 recv。"""
        self.alive = False
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class NetManager:
    def __init__(self, on_frame: Callable[[bytes, str], None],
                 on_event: Callable[[dict], None]) -> None:
        self._on_frame = on_frame
        self._on_event = on_event
        self._lock = threading.RLock()
        self.kind = ""
        self.params: dict = {}
        self._peers: dict[str, _Peer] = {}
        self._listener: socket.socket | None = None
        self._udp: socket.socket | None = None
        self._udp_peer: tuple | None = None
        # 必须在 __init__ 建立：open() 会读 self._framing_rules / self.gap_ms。
        # 曾误把这两行写在 _make_udp_policy() 的 return 之后（死代码），
        # 导致首次 link.connect 不先 framing.set 就 AttributeError。
        self.gap_ms = GAP_DEFAULT_MS
        self._framing_rules: list = []
        self._udp_policy = self._make_udp_policy()
        self._running = threading.Event()
        # 连接代际：每次 open/close 递增，后台线程只认自己启动时的代际，
        # 防止关闭后重连时旧线程观察到新的 _running/socket 而干扰新连接。
        self._generation = 0
        self._accept_thread: threading.Thread | None = None
        self._udp_thread: threading.Thread | None = None
        self._peer_threads: list[threading.Thread] = []
        self._last_peer: str | None = None
        self.rx_bytes = 0
        self.tx_bytes = 0

    def _make_udp_policy(self, gap_ms: int = 15, rules: list | None = None) -> FramingPolicy:
        def on_drop(reason: str, nbytes: int) -> None:
            self._on_event({"type": "framing_drop", "reason": reason,
                            "bytes": nbytes, "link": "udp"})
        return FramingPolicy(gap_ms=gap_ms, rules=rules, on_drop=on_drop)

    # ---------- 状态 ----------
    @property
    def is_open(self) -> bool:
        return self._running.is_set()

    def status(self) -> dict:
        with self._lock:
            return {
                "open": self.is_open,
                "kind": self.kind,
                "params": dict(self.params),
                "peers": sorted(self._peers),
                "last_peer": self._last_peer,
                "rx_bytes": self.rx_bytes,
                "tx_bytes": self.tx_bytes,
            }

    # ---------- 断帧规则 ----------
    def set_framing(self, rules: list | None = None, gap_ms: int | None = None) -> dict:
        """运行时切换所有 peer + UDP 的断帧规则，不打断连接。"""
        from .framing import make_rule
        parsed = [make_rule(r) if isinstance(r, dict) else r for r in (rules or [])]
        with self._lock:
            peers = list(self._peers.values())
            for peer in peers:
                peer.policy.set_rules(parsed)
            self._udp_policy.set_rules(parsed)
            self._framing_rules = parsed
            if gap_ms is not None:
                g = max(1, int(gap_ms)) / 1000.0
                for peer in peers:
                    peer.policy.gap = g
                self._udp_policy.gap = g
                self.gap_ms = int(gap_ms)
                if self.params:
                    self.params["gap_ms"] = int(gap_ms)
        return {"mode": "rules" if parsed else "gap", "rules": len(parsed),
                "peers": len(peers), "open": self.is_open}

    def framing_status(self) -> dict:
        with self._lock:
            rules = getattr(self, "_framing_rules", [])
            policies = [p.policy for p in self._peers.values()] + [self._udp_policy]
            health = {
                "dropped_bytes": sum(p.dropped_bytes for p in policies),
                "dropped_chunks": sum(p.dropped_chunks for p in policies),
                "overflows": sum(p.overflows for p in policies),
                "pending": sum(len(p._acc) if p.rules else 0 for p in policies),
            }
            return {
                "mode": "rules" if rules else "gap",
                "rules": [r.to_dict() for r in rules],
                "gap_ms": self.gap_ms,
                "peers": len(self._peers),
                "health": health,
            }

    # ---------- 打开 ----------
    def open(self, kind: str, remote_ip: str = "", remote_port: int = 0,
             local_ip: str = "", local_port: int = 0, gap_ms: int = GAP_DEFAULT_MS) -> dict:
        kind = kind.lower()
        if kind not in ("tcp-c", "tcp-s", "udp"):
            raise ValueError(f"不支持的类型 {kind}，只能是 tcp-c / tcp-s / udp")
        with self._lock:
            if self.is_open:
                raise RuntimeError("连接已打开，请先断开")
            self._generation += 1
            self.kind = kind
            self.gap_ms = max(1, gap_ms)
            self.rx_bytes = 0
            self.tx_bytes = 0
            self._peers.clear()
            self._peer_threads.clear()
            self._last_peer = None
            self._udp_peer = None
            self._udp_policy = self._make_udp_policy(gap_ms=self.gap_ms,
                                                     rules=self._framing_rules)
            self.params = {
                "kind": kind, "remote_ip": remote_ip, "remote_port": remote_port,
                "local_ip": local_ip, "local_port": local_port, "gap_ms": self.gap_ms,
            }
            self._running.set()

            if kind == "tcp-c":
                self._open_client(remote_ip, remote_port, local_ip, local_port)
            elif kind == "tcp-s":
                self._open_server(local_ip, local_port)
            else:
                self._open_udp(remote_ip, remote_port, local_ip, local_port)

        self._on_event({"type": "link", "state": "open", **self.params})
        return self.status()

    def _open_client(self, remote_ip: str, remote_port: int, local_ip: str, local_port: int) -> None:
        if not remote_ip or not remote_port:
            self._running.clear()
            raise ValueError("tcp-c 需要 remote_ip 和 remote_port")
        # 自连防护：本地端口 == 远端端口 且目标是本机时，客户端会连到自己刚绑的端口，
        # 表现为"发什么收什么"，把请求当成应答。
        if local_port and int(local_port) == int(remote_port) and remote_ip in (
                "127.0.0.1", "localhost", "0.0.0.0", "::1"):
            self._running.clear()
            raise ValueError(
                f"本地端口与远端端口都是 {remote_port} 且目标是本机，会连到自己。"
                f"请把本地端口留空或改成 0")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if local_ip or local_port:
            sock.bind((local_ip or "0.0.0.0", int(local_port or 0)))
        sock.settimeout(5.0)
        try:
            sock.connect((remote_ip, int(remote_port)))
        except OSError as exc:
            sock.close()
            self._running.clear()
            raise ConnectionError(f"连接 {remote_ip}:{remote_port} 失败: {exc}") from exc
        sock.settimeout(0.02)
        peer = _Peer(sock, (remote_ip, int(remote_port)), self.gap_ms, self._emit, self._on_event,
                     self._framing_rules, on_closed=self._on_peer_closed,
                     generation=self._generation)
        self._peers[peer.key] = peer
        self._peer_threads.append(peer.thread)
        self._last_peer = peer.key
        peer.start()

    def _open_server(self, local_ip: str, local_port: int) -> None:
        if not local_port:
            self._running.clear()
            raise ValueError("tcp-s 需要 local_port 作为监听端口")
        ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            ls.bind((local_ip or "0.0.0.0", int(local_port)))
            ls.listen(8)
        except OSError as exc:
            ls.close()
            self._running.clear()
            raise ConnectionError(f"监听 {local_ip or '0.0.0.0'}:{local_port} 失败: {exc}") from exc
        ls.settimeout(0.2)
        self._listener = ls
        self._accept_thread = threading.Thread(target=self._accept_loop, name="net-accept", daemon=True)
        self._accept_thread.start()

    def _accept_loop(self) -> None:
        # 捕获本次连接的 listener 与代际，绝不在循环里重读 self._listener：
        # 旧线程若因调度延迟在 close→重连后才醒来，也不该碰到新 socket。
        ls = self._listener
        gen = self._generation
        if ls is None:
            return
        while self._running.is_set() and self._generation == gen:
            try:
                sock, addr = ls.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if not self._running.is_set() or self._generation != gen:
                sock.close()          # 已关闭/换代，丢弃这个迟到的连接
                break
            sock.settimeout(0.02)
            peer = _Peer(sock, addr, self.gap_ms, self._emit, self._on_event, self._framing_rules,
                         on_closed=self._on_peer_closed, generation=gen)
            with self._lock:
                self._peers[peer.key] = peer
                self._peer_threads.append(peer.thread)
                self._last_peer = peer.key
            self._on_event({"type": "net", "state": "peer_connected", "peer": peer.key})
            peer.start()

    def _open_udp(self, remote_ip: str, remote_port: int, local_ip: str, local_port: int) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((local_ip or "0.0.0.0", int(local_port or 0)))
        except OSError as exc:
            s.close()
            self._running.clear()
            raise ConnectionError(f"UDP 绑定 {local_ip or '0.0.0.0'}:{local_port} 失败: {exc}") from exc
        s.settimeout(0.05)
        self._udp = s
        if remote_ip and remote_port:
            self._udp_peer = (remote_ip, int(remote_port))
        self._udp_thread = threading.Thread(target=self._udp_loop, name="net-udp", daemon=True)
        self._udp_thread.start()

    def _udp_loop(self) -> None:
        # 与 _accept_loop 同理：只引用本次连接的 socket 与代际。
        s = self._udp
        gen = self._generation
        if s is None:
            return
        while self._running.is_set() and self._generation == gen:
            try:
                data, addr = s.recvfrom(4096)
            except socket.timeout:
                if self._udp_policy.ready():
                    frame = self._udp_policy.pop()
                    if frame:
                        self._emit(frame, self._last_peer or "udp")
                continue
            except OSError:
                break
            if not self._running.is_set() or self._generation != gen:
                break
            self._udp_peer = addr
            self._last_peer = f"{addr[0]}:{addr[1]}"
            self._udp_policy.feed(data)
            if self._udp_policy.ready():
                frame = self._udp_policy.pop()
                if frame:
                    self._emit(frame, self._last_peer)

    # ---------- 发送 ----------
    def write(self, data: bytes, target: str | None = None) -> dict:
        if not self.is_open:
            raise RuntimeError("连接未打开")
        with self._lock:
            kind = self.kind
            peers = list(self._peers.values())
            last = self._last_peer
        if kind == "udp":
            s = self._udp
            if s is None:
                raise RuntimeError("UDP 套接字不可用")
            if not self._udp_peer:
                raise RuntimeError("UDP 还没有对端地址，先收到一包或指定 remote_ip/remote_port")
            s.sendto(data, self._udp_peer)
            self.tx_bytes += len(data)
            return {"written": len(data), "target": f"{self._udp_peer[0]}:{self._udp_peer[1]}",
                    "hex": " ".join(f"{b:02X}" for b in data)}
        # 只考虑仍存活的连接：Peer 断开后可能还没来得及从字典移除，
        # 或 _last_peer 仍指向它，发送前一律过滤。
        peers = [p for p in peers if p.alive]
        if not peers:
            raise RuntimeError("没有已连接的客户端")
        if target:
            chosen = [p for p in peers if p.key == target]
            if not chosen:
                raise ValueError(f"找不到目标 {target}，现有 {[p.key for p in peers]}")
        else:
            chosen = [p for p in peers if p.key == last] or peers[:1]
        sent = 0
        for peer in chosen:
            try:
                sent += peer.write(data)
            except OSError as exc:
                raise ConnectionError(f"发送到 {peer.key} 失败: {exc}") from exc
        self.tx_bytes += sent
        return {"written": sent, "target": ",".join(p.key for p in chosen),
                "hex": " ".join(f"{b:02X}" for b in data)}

    # ---------- 关闭 ----------
    def close(self) -> dict:
        """关闭连接并等待后台线程退出。

        顺序很关键：先 clear running + 递增代际（让循环条件失效），
        再关 socket 唤醒阻塞中的 accept/recv/recvfrom，最后 join 线程。
        这样 close() 返回后不会有旧线程残留去访问重连后的新 socket。
        """
        with self._lock:
            self._running.clear()
            self._generation += 1
            peers = list(self._peers.values())
            self._peers.clear()
            self._last_peer = None
            listener, self._listener = self._listener, None
            udp, self._udp = self._udp, None
            accept_thread, self._accept_thread = self._accept_thread, None
            udp_thread, self._udp_thread = self._udp_thread, None
            peer_threads = self._peer_threads[:]
        # 1) 关监听/UDP socket，唤醒阻塞的 accept/recvfrom
        for sock in (listener, udp):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        # 2) 关所有 Peer，唤醒阻塞的 recv
        for peer in peers:
            peer.close()
        # 3) join 后台线程；超时不静默，记事件供观测
        threads = [t for t in ([accept_thread, udp_thread] + peer_threads)
                   if t is not None and t.is_alive()
                   and t is not threading.current_thread()]
        stuck: list[str] = []
        for t in threads:
            t.join(timeout=1.0)
            if t.is_alive():
                stuck.append(t.name)
        if stuck:
            self._on_event({"type": "net", "state": "thread_stuck", "threads": stuck})
        self._on_event({"type": "link", "state": "closed", **self.params})
        return {"closed": True, "peers": len(peers), "threads_left": stuck}

    # ---------- 内部 ----------
    def _on_peer_closed(self, peer: _Peer) -> None:
        """Peer 退出回调：按对象身份注销，避免误删同地址的新连接。"""
        with self._lock:
            current = self._peers.get(peer.key)
            if current is not peer:
                return  # 已被 close() 清空或同地址新连接已替换，不动
            del self._peers[peer.key]
            if self._last_peer == peer.key:
                # 目标断开了：自动切到仍然存活的连接，否则置空
                alive = [p.key for p in self._peers.values() if p.alive]
                self._last_peer = alive[-1] if alive else None

    def _emit(self, raw: bytes, peer: str) -> None:
        self.rx_bytes += len(raw)
        with self._lock:
            self._last_peer = peer
        self._on_frame(raw, peer)
