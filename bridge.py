"""Tiny HTTP CONNECT proxy that tunnels through an upstream SOCKS5 (with auth)."""
import json, socket, struct, sys, threading, time

import os as _os
LISTEN = ("127.0.0.1", int(_os.environ.get("BRIDGE_PORT", "3130")))
UP = (_os.environ.get("UP_HOST", "181.104.117.17"), int(_os.environ.get("UP_PORT", "1080")))
UP_USER, UP_PASS = _os.environ.get("UP_USER", "fx"), _os.environ.get("UP_PASS", "zFEigWr4ctmn2e0G")

# 上游可热切换：批跑脚本写 /opt/deepseek2api/upstream.json，这里 5 秒缓存一次
_UP_FILE = _os.environ.get("UP_FILE", "/opt/deepseek2api/upstream.json")
_up_cache = {"t": 0.0, "v": None}


def current_up():
    now = time.time()
    if now - _up_cache["t"] < 5 and _up_cache["v"]:
        return _up_cache["v"]
    try:
        d = json.load(open(_UP_FILE))
        v = (d["host"], int(d["port"]), d.get("user", "fx"), d.get("pass", ""))
    except Exception:
        v = (UP[0], UP[1], UP_USER, UP_PASS)
    _up_cache.update(t=now, v=v)
    return v


def socks_connect(host, port, timeout=30):
    h_, p_, u_, pw_ = current_up()
    s = socket.create_connection((h_, p_), timeout=timeout)
    s.sendall(b"\x05\x01\x02")
    if s.recv(2) != b"\x05\x02":
        raise RuntimeError("socks: no auth method")
    u, p = u_.encode(), pw_.encode()
    s.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(p)]) + p)
    if s.recv(2)[1] != 0:
        raise RuntimeError("socks: auth failed")
    h = host.encode()
    s.sendall(b"\x05\x01\x00\x03" + bytes([len(h)]) + h + struct.pack(">H", port))
    rep = s.recv(4)
    if len(rep) < 2 or rep[1] != 0:
        raise RuntimeError(f"socks: connect failed {rep!r}")
    atyp = rep[3] if len(rep) > 3 else 1
    if atyp == 1:
        s.recv(4)
    elif atyp == 3:
        n = s.recv(1)[0]; s.recv(n)
    elif atyp == 4:
        s.recv(16)
    s.recv(2)
    return s


def pipe(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except Exception:
        pass
    finally:
        for x in (a, b):
            try:
                x.close()
            except Exception:
                pass


def handle(cli):
    try:
        buf = b""
        while b"\r\n\r\n" not in buf:
            d = cli.recv(4096)
            if not d:
                cli.close(); return
            buf += d
        line = buf.split(b"\r\n")[0].decode(errors="replace")
        parts = line.split()
        if parts[0].upper() != "CONNECT":
            cli.sendall(b"HTTP/1.1 405 Only CONNECT\r\n\r\n"); cli.close(); return
        host, _, port = parts[1].rpartition(":")
        up = socks_connect(host, int(port))
        cli.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        threading.Thread(target=pipe, args=(cli, up), daemon=True).start()
        pipe(up, cli)
    except Exception as e:
        try:
            cli.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            cli.close()
        except Exception:
            pass
        print("ERR", e, flush=True)


def main():
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(LISTEN)
    srv.listen(64)
    print(f"bridge {LISTEN} -> socks {UP}", flush=True)
    while True:
        c, _ = srv.accept()
        threading.Thread(target=handle, args=(c,), daemon=True).start()


if __name__ == "__main__":
    main()
