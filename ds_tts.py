"""DeepSeek TTS over the app WebSocket protocol.

Reverse-engineered flow (web-tts chunk 74268):
  1. POST /api/v0/auth/ticket {"scope":"tts"}                    -> {"ticket": "..."}
  2. WS  wss://chat.deepseek.com/api/v0/chat/tts/
         ?chat_session_id=<sid>&message_id=<mid>&ticket=<t>&mode=manual&format=opus
  3. text frames: {"event":"ready","audio_id":...} ... {"event":"finish","code":0}
     binary frames: [uint32 BE seq][opus packet]
  4. `format=mp3` is rejected with HTTP 400; only `opus` is served, so we mux the
     packets into Ogg/Opus and hand them to ffmpeg for mp3.
"""
from __future__ import annotations

import asyncio
import json
import struct
import subprocess
import tempfile
from typing import Any

import httpx
import websockets

WS_URL = "wss://chat.deepseek.com/api/v0/chat/tts/"
TICKET_URL = "https://chat.deepseek.com/api/v0/auth/ticket"


def _crc_table() -> list[int]:
    poly, table = 0x04C11DB7, []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ poly) & 0xFFFFFFFF if r & 0x80000000 else (r << 1) & 0xFFFFFFFF
        table.append(r)
    return table


_CRC = _crc_table()


def _crc(data: bytes) -> int:
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC[((crc >> 24) & 0xFF) ^ b]
    return crc


def _page(seq: int, granule: int, packets: list[bytes], serial: int, header_type: int = 0) -> bytes:
    segs = []
    for p in packets:
        n = len(p)
        while n >= 255:
            segs.append(255)
            n -= 255
        segs.append(n)
    hdr = b"OggS" + b"\x00" + bytes([header_type]) + struct.pack("<Q", granule) + struct.pack("<I", serial)
    hdr += struct.pack("<I", seq) + b"\x00\x00\x00\x00" + bytes([len(segs)]) + bytes(segs)
    body = b"".join(packets)
    page = hdr + body
    crc = _crc(page)
    return page[:22] + struct.pack("<I", crc) + page[26:]


_FRAME_MS = {0: 10, 1: 20, 2: 40, 3: 60, 4: 10, 5: 20, 6: 40, 7: 60,
             8: 10, 9: 20, 10: 40, 11: 60, 12: 10, 13: 20, 14: 10, 15: 20}


def _packet_samples(pkt: bytes) -> int:
    """Samples (48 kHz) carried by one Opus packet, from its TOC byte."""
    if not pkt:
        return 960
    toc = pkt[0]
    cfg, c = toc >> 3, toc & 0x03
    ms = _FRAME_MS.get(cfg, 20)
    if c == 0:
        n = 1
    elif c in (1, 2):
        n = c
    else:
        n = (pkt[1] & 0x3F) if len(pkt) > 1 else 1
        n = max(n, 1)
    return int(ms * 48) * n


def opus_packets_to_ogg(packets: list[bytes], channels: int = 1, preskip: int = 312) -> bytes:
    serial = 0x5D5E_1234
    head = b"OpusHead" + bytes([1, channels]) + struct.pack("<H", preskip) + struct.pack("<I", 48000)
    head += struct.pack("<h", 0) + bytes([0])
    tags = b"OpusTags" + struct.pack("<I", 9) + b"deepseek" + struct.pack("<I", 0)
    out = [_page(0, 0, [head], serial, 0x02), _page(1, 0, [tags], serial, 0)]
    granule = preskip
    seq = 2
    for i, p in enumerate(packets):
        granule += _packet_samples(p)
        last = i == len(packets) - 1
        out.append(_page(seq, granule, [p], serial, 0x04 if last else 0x00))
        seq += 1
    return b"".join(out)


def ogg_to_mp3(ogg: bytes, bitrate: str = "64k") -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".opus", delete=True) as src, \
            tempfile.NamedTemporaryFile(suffix=".mp3", delete=True) as dst:
        src.write(ogg); src.flush()
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", src.name, "-c:a", "libmp3lame",
                        "-b:a", bitrate, dst.name], check=True, timeout=60)
        dst.seek(0)
        return dst.read()


def _headers(token: str) -> dict[str, str]:
    return {
        "authorization": f"Bearer {token}",
        "x-client-platform": "android",
        "x-client-version": "2.8.0",
        "x-client-bundle-id": "com.deepseek.chat",
        "x-client-locale": "en_US",
        "User-Agent": "DeepSeek/2.8.0 Android/34",
        "Origin": "https://chat.deepseek.com",
    }


def fetch_ticket(token: str, proxy: str | None = None) -> str:
    with httpx.Client(proxy=proxy, timeout=30, http2=True, headers=_headers(token)) as c:
        r = c.post(TICKET_URL, json={"scope": "tts"})
        r.raise_for_status()
        return r.json()["data"]["biz_data"]["ticket"]


async def synth_opus(session_id: str, message_id: int, token: str, proxy: str | None = None,
                     timeout: float = 40.0) -> tuple[list[bytes], str]:
    ticket = await asyncio.to_thread(fetch_ticket, token, proxy)
    url = (f"{WS_URL}?chat_session_id={session_id}&message_id={message_id}"
           f"&ticket={ticket}&mode=manual&format=opus")
    frames: list[bytes] = []
    audio_id = ""
    async with websockets.connect(url, additional_headers=_headers(token), proxy=proxy,
                                  open_timeout=20, max_size=None) as ws:
        while True:
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=timeout)
            except Exception:
                break
            if isinstance(msg, (bytes, bytearray)):
                frames.append(bytes(msg))
            else:
                try:
                    ev = json.loads(msg)
                except Exception:
                    continue
                if ev.get("event") == "ready":
                    audio_id = ev.get("audio_id", "")
                if ev.get("event") == "finish":
                    break
    packets = [f[4:] for f in frames if len(f) > 4]
    return packets, audio_id


def synthesize(session_id: str, message_id: int, token: str, proxy: str | None = None,
               fmt: str = "mp3") -> bytes:
    """Return audio bytes (mp3 by default) for an assistant message."""
    packets, _ = asyncio.run(synth_opus(session_id, message_id, token, proxy))
    if not packets:
        raise RuntimeError("tts returned no audio frames")
    ogg = opus_packets_to_ogg(packets)
    if fmt == "opus":
        return ogg
    return ogg_to_mp3(ogg)
