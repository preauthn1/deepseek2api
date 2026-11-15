"""DeepSeekHashV1 PoW solver — wasm-backed (wasm_solve from sha3_wasm_bg).

Upstream brute-force assumed ``difficulty`` was a search bound and that
``challenge`` equalled the hash; the real contract is that the wasm module
searches for the answer itself and ``difficulty`` is a float target factor
(chat: 144000, register: 160000, guest: 20).
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import struct
from pathlib import Path
from typing import Any

WASM_PATH = Path(
    os.environ.get("DS_POW_WASM", str(Path(__file__).resolve().parents[1] / "sha3_wasm_bg.7b9ca65ddd.wasm"))
)

_cache: dict[str, Any] = {}


def _exports():
    if "wasm_solve" in _cache:
        return _cache
    from wasmtime import Linker, Module, Store

    store = Store()
    linker = Linker(store.engine)
    module = Module(store.engine, WASM_PATH.read_bytes())
    instance = linker.instantiate(store, module)
    exports = instance.exports(store)
    _cache.update(
        store=store,
        memory=exports["memory"],
        add_to_stack=exports["__wbindgen_add_to_stack_pointer"],
        alloc=exports["__wbindgen_export_0"],
        wasm_solve=exports["wasm_solve"],
    )
    return _cache


def solve_deepseek_hash_v1(salt: str, expire_at: int, challenge_hex: str,
                           difficulty: int | float, algorithm: str = "DeepSeekHashV1") -> int:
    """Return the PoW answer, or -1 when the wasm reports failure."""
    ex = _exports()
    store = ex["store"]
    memory = ex["memory"]

    def write(offset: int, data: bytes) -> None:
        base = ctypes.cast(memory.data_ptr(store), ctypes.c_void_p).value
        ctypes.memmove(base + offset, data, len(data))

    def read(offset: int, size: int) -> bytes:
        base = ctypes.cast(memory.data_ptr(store), ctypes.c_void_p).value
        return ctypes.string_at(base + offset, size)

    def enc(text: str):
        data = text.encode()
        ptr = ex["alloc"](store, len(data), 1)
        ptr = int(ptr.value) if hasattr(ptr, "value") else int(ptr)
        write(ptr, data)
        return ptr, len(data)

    prefix = f"{salt}_{expire_at}_"
    retptr = ex["add_to_stack"](store, -16)
    p1, l1 = enc(challenge_hex)
    p2, l2 = enc(prefix)
    ex["wasm_solve"](store, retptr, p1, l1, p2, l2, float(difficulty))
    status = struct.unpack("<i", read(retptr, 4))[0]
    value = struct.unpack("<d", read(retptr + 8, 8))[0]
    ex["add_to_stack"](store, 16)
    return int(value) if status else -1


def _answer(challenge_obj: dict[str, Any]) -> int:
    ans = solve_deepseek_hash_v1(
        salt=challenge_obj["salt"],
        expire_at=int(challenge_obj["expire_at"]),
        challenge_hex=challenge_obj["challenge"],
        difficulty=int(challenge_obj.get("difficulty", 144000)),
        algorithm=challenge_obj.get("algorithm", "DeepSeekHashV1"),
    )
    if ans < 0:
        raise RuntimeError(
            f"DeepSeekHashV1 PoW not solved (difficulty={challenge_obj.get('difficulty')})"
        )
    return ans


def build_pow_response_header(challenge_obj: dict[str, Any], target_path: str | None = None) -> str:
    solution = {
        "algorithm": challenge_obj.get("algorithm", "DeepSeekHashV1"),
        "challenge": challenge_obj["challenge"],
        "salt": challenge_obj["salt"],
        "signature": challenge_obj.get("signature", ""),
        "answer": _answer(challenge_obj),
    }
    tp = target_path or challenge_obj.get("target_path")
    if tp:
        solution["target_path"] = tp
    raw = json.dumps(solution, separators=(",", ":")).encode()
    return base64.b64encode(raw).decode()


def build_guest_pow_response_header(challenge_obj: dict[str, Any]) -> str:
    raw = json.dumps({"salt": challenge_obj["salt"], "answer": _answer(challenge_obj)},
                     separators=(",", ":")).encode()
    return base64.b64encode(raw).decode()
