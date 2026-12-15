"""NetManager 连接生命周期回归：Peer 断开注销 + 目标切换 + 快速重连线程隔离。

    python tests/check_net_lifecycle.py

全部用 127.0.0.1 真实 socket，不依赖外部服务。
"""

from __future__ import annotations

import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.net_mgr import NetManager  # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_for(pred, timeout: float = 3.0, interval: float = 0.02) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(interval)
    return False


def main() -> int:
    # ---------- 场景 1：TCP 服务端多客户端断开后 Peer 注销与目标切换 ----------
    port = free_port()
    events: list[dict] = []
    frames: list[bytes] = []
    net = NetManager(on_frame=lambda raw, peer: frames.append(raw),
                     on_event=lambda e: events.append(e))
    try:
        net.open("tcp-s", local_port=port)
        a = socket.create_connection(("127.0.0.1", port), timeout=2)
        b = socket.create_connection(("127.0.0.1", port), timeout=2)
        ck("两个客户端连接成功", wait_for(lambda: len(net.status()["peers"]) == 2),
           str(net.status()))

        # 断开最后连接的 B（它是 _last_peer）；先记端口，关闭后 getsockname 会抛 10038
        b_port = b.getsockname()[1]
        b.close()
        ck("B 断开后从 peers 注销", wait_for(lambda: len(net.status()["peers"]) == 1),
           str(net.status()))
        ck("peer_closed 事件已发", any(e.get("state") == "peer_closed" for e in events))
        last = net.status()["last_peer"]
        ck("_last_peer 切换到存活的 A", last != f"127.0.0.1:{b_port}" and last is not None,
           f"last={last}")

        # 仍能发到 A（write 不该选已断的 B）
        out = net.write(b"PING-A")
        ck("断连后 write 仍成功（不发到已断连接）", out.get("written") == 6, str(out))
        # A 应收到数据（设置短超时验证真实送达）
        a.settimeout(2)
        ck("存活客户端收到数据", a.recv(64) == b"PING-A")

        # 断开 A，peers 清空，write 报无客户端
        a.close()
        ck("A 断开后 peers 清空", wait_for(lambda: len(net.status()["peers"]) == 0),
           str(net.status()))
        try:
            net.write(b"NO-PEER")
            ck("无连接时 write 报错", False, "未抛异常")
        except RuntimeError:
            ck("无连接时 write 报错", True)
    except Exception as exc:  # noqa: BLE001
        ck("场景1 未抛异常", False, f"{type(exc).__name__}: {exc}")
    finally:
        net.close()

    # ---------- 场景 2：TCP 服务端快速关闭重连，旧线程不干扰 ----------
    port2 = free_port()
    frames2: list[bytes] = []
    net2 = NetManager(on_frame=lambda raw, peer: frames2.append(raw), on_event=lambda e: None)
    try:
        for i in range(30):
            net2.open("tcp-s", local_port=port2)
            c = socket.create_connection(("127.0.0.1", port2), timeout=2)
            # 等连接注册
            wait_for(lambda: len(net2.status()["peers"]) == 1, timeout=1)
            c.sendall(b"HELLO")
            wait_for(lambda: len(frames2) >= i + 1, timeout=1)
            c.close()
            net2.close()
        ck("TCP 快速 close/open 30 次无异常", True)
        ck("每轮帧都被正确接收（无重复/丢失）", len(frames2) == 30, f"frames={len(frames2)}")
        all_threads = [t for t in ([net2._accept_thread, net2._udp_thread]
                                   + net2._peer_threads) if t is not None]
        ck("关闭后无残留后台线程",
           all(not t.is_alive() for t in all_threads),
           str([t.name for t in all_threads if t.is_alive()]))
    except Exception as exc:  # noqa: BLE001
        ck("场景2 未抛异常", False, f"{type(exc).__name__}: {exc}")
    finally:
        if net2.is_open:
            net2.close()

    # ---------- 场景 3：UDP 快速关闭重连 ----------
    net3 = NetManager(on_frame=lambda raw, peer: None, on_event=lambda e: None)
    try:
        for i in range(30):
            net3.open("udp", local_port=0)
            net3.close()
        ck("UDP 快速 close/open 30 次无异常", True)
        ck("UDP 关闭后无残留线程",
           net3._udp_thread is None or not net3._udp_thread.is_alive())
    except Exception as exc:  # noqa: BLE001
        ck("场景3 未抛异常", False, f"{type(exc).__name__}: {exc}")
    finally:
        if net3.is_open:
            net3.close()

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
