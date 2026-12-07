"""本地快照的标准库加密与只读辅助；不访问账号、配置或进程内存。"""
from __future__ import annotations

import contextlib
import ctypes
import hashlib
import hmac
import os
import sqlite3
import struct
import tempfile
from pathlib import Path

from .base import SourceError

PAGE_SIZE = 4096
SQLITE_HEADER = b"SQLite format 3\x00"


class BCryptAES:
    """Windows CNG AES-ECB；CBC 由整块解密和异或组合，不使用填充。"""

    def __init__(self, key: bytes):
        if os.name != "nt":
            raise SourceError("加密本地库仅支持 Windows；请在 Windows 上重试。")
        self._alg = ctypes.c_void_p()
        self._key = ctypes.c_void_p()
        self._object = None
        self._api = ctypes.WinDLL("bcrypt", use_last_error=True)
        handle, pointer, ulong = ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong
        signatures = {
            "BCryptOpenAlgorithmProvider": [ctypes.POINTER(handle), ctypes.c_wchar_p, ctypes.c_wchar_p, ulong],
            "BCryptSetProperty": [handle, ctypes.c_wchar_p, pointer, ulong, ulong],
            "BCryptGetProperty": [handle, ctypes.c_wchar_p, pointer, ulong, ctypes.POINTER(ulong), ulong],
            "BCryptGenerateSymmetricKey": [handle, ctypes.POINTER(handle), pointer, ulong, pointer, ulong, ulong],
            "BCryptDecrypt": [handle, pointer, ulong, pointer, pointer, ulong, pointer, ulong, ctypes.POINTER(ulong), ulong],
            "BCryptDestroyKey": [handle],
            "BCryptCloseAlgorithmProvider": [handle, ulong],
        }
        for name, args in signatures.items():
            function = getattr(self._api, name)
            function.argtypes, function.restype = args, ctypes.c_long
        try:
            self._check(self._api.BCryptOpenAlgorithmProvider(ctypes.byref(self._alg), "AES", None, 0))
            mode = ctypes.create_unicode_buffer("ChainingModeECB")
            self._check(self._api.BCryptSetProperty(self._alg, "ChainingMode", mode, ctypes.sizeof(mode), 0))
            length, got = ulong(), ulong()
            self._check(self._api.BCryptGetProperty(self._alg, "ObjectLength", ctypes.byref(length), ctypes.sizeof(length), ctypes.byref(got), 0))
            self._object = ctypes.create_string_buffer(length.value)
            secret = ctypes.create_string_buffer(key, len(key))
            self._check(self._api.BCryptGenerateSymmetricKey(self._alg, ctypes.byref(self._key), self._object, length.value, secret, len(key), 0))
        except Exception:
            self.close()
            raise

    @staticmethod
    def _check(status):
        if status < 0:
            raise SourceError("系统解密失败；请确认 Windows 加密服务可用后重试。")

    def decrypt(self, data: bytes) -> bytes:
        if not data or len(data) % 16:
            raise SourceError("数据库密文块不完整；请重新复制数据库后重试。")
        source, result = ctypes.create_string_buffer(data, len(data)), ctypes.create_string_buffer(len(data))
        got = ctypes.c_ulong()
        self._check(self._api.BCryptDecrypt(self._key, source, len(data), None, None, 0, result, len(data), ctypes.byref(got), 0))
        if got.value != len(data):
            raise SourceError("系统返回了不完整的解密结果；请重试。")
        return result.raw[:got.value]

    def close(self):
        if self._key.value:
            self._api.BCryptDestroyKey(self._key)
            self._key = ctypes.c_void_p()
        if self._alg.value:
            self._api.BCryptCloseAlgorithmProvider(self._alg, 0)
            self._alg = ctypes.c_void_p()
        self._object = None


def read_shared(path: Path) -> bytes:
    """共享只读打开源文件；绝不创建源文件或写入 SHM。"""
    if os.name != "nt":
        return path.read_bytes()
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p]
    api.CreateFileW.restype = ctypes.c_void_p
    api.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p]
    api.ReadFile.restype = ctypes.c_int
    api.CloseHandle.argtypes = [ctypes.c_void_p]
    api.CloseHandle.restype = ctypes.c_int
    handle = api.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    chunks = []
    try:
        buffer, got = ctypes.create_string_buffer(1024 * 1024), ctypes.c_ulong()
        while True:
            if not api.ReadFile(handle, buffer, len(buffer), ctypes.byref(got), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if not got.value:
                return b"".join(chunks)
            chunks.append(buffer.raw[:got.value])
    finally:
        api.CloseHandle(handle)


def derive_key_v3(uid: str, salt: bytes) -> bytes:
    derived = hashlib.pbkdf2_hmac("sha1", uid.encode("ascii") + salt, b"666DingT", 1000, dklen=32)
    return hashlib.md5(derived).hexdigest()[:16].encode("ascii")


def _checksum(data, state=(0, 0), endian="<"):
    a, b = state
    for x, y in struct.iter_unpack(endian + "II", data):
        a = (a + x + b) & 0xFFFFFFFF
        b = (b + y + a) & 0xFFFFFFFF
    return a, b


def committed_frames(wal: bytes, page_size: int):
    """校验 salt、滚动 checksum，只返回最后一次完整提交之前的帧。"""
    if not wal:
        return []
    if len(wal) < 32:
        raise SourceError("数据库日志头不完整；请稍后重试或退出客户端后再试。")
    magic, version, size = struct.unpack(">III", wal[:12])
    if magic not in (0x377F0682, 0x377F0683) or version != 3007000 or size != page_size:
        raise SourceError("数据库日志格式不兼容；请确认客户端版本与数据库文件。")
    endian = "<" if magic == 0x377F0682 else ">"
    state = _checksum(wal[:24], endian=endian)
    if state != struct.unpack(">II", wal[24:32]):
        raise SourceError("数据库日志校验失败；请稍后重试或重新复制完整数据库。")
    frames, committed = [], 0
    for offset in range(32, len(wal) - page_size - 23, page_size + 24):
        header, page = wal[offset:offset + 24], wal[offset + 24:offset + 24 + page_size]
        number, db_size = struct.unpack(">II", header[:8])
        if header[8:16] != wal[16:24]:
            break  # WAL 重用时尾部可能留有上一代帧。
        if not number:
            raise SourceError("数据库日志页编号无效；请重新复制完整数据库。")
        state = _checksum(header[:8] + page, state, endian)
        if state != struct.unpack(">II", header[16:24]):
            raise SourceError("数据库日志帧校验失败；请稍后重试或退出客户端后再试。")
        frames.append((number, db_size, page))
        if db_size:
            committed = len(frames)
    return frames[:committed]


def _signature(path: Path):
    info = path.stat()
    return info.st_size, info.st_mtime_ns, info.st_ino


def _optional_signature(path: Path):
    try:
        return _signature(path)
    except FileNotFoundError:
        return None


def _capture(path: Path):
    wal_path = Path(str(path) + "-wal")
    for _ in range(3):
        before = _signature(path), _optional_signature(wal_path)
        main = read_shared(path)
        try:
            wal = read_shared(wal_path) if before[1] else b""
        except FileNotFoundError:
            continue
        after = _signature(path), _optional_signature(wal_path)
        if before == after:
            return main, wal
    raise SourceError("数据库正在写入，暂时无法取得一致快照；请稍后重试或退出客户端后再试。")


def _wechat_page(page: bytes, number: int, key: bytes, salt: bytes, engine) -> bytes:
    start = 16 if number == 1 else 0
    mac_key = hashlib.pbkdf2_hmac("sha512", key, bytes(x ^ 0x3A for x in salt), 2, 32)
    digest = hmac.new(mac_key, page[start:4032] + struct.pack("<I", number), hashlib.sha512).digest()
    if not hmac.compare_digest(digest, page[4032:4096]):
        raise SourceError("微信密钥校验失败或数据库已损坏；请核对当前账号的 64 位 raw key，再重新复制数据库。")
    ciphertext, iv = page[start:4016], page[4016:4032]
    decoded = engine.decrypt(ciphertext)
    shifted = iv + ciphertext[:-16]
    body = bytes(a ^ b for a, b in zip(decoded, shifted))
    return (SQLITE_HEADER if number == 1 else b"") + body + bytes(80)


def rebuild(main: bytes, wal: bytes, platform: str, key: bytes | None, plaintext=False) -> bytes:
    """从源字节重建已提交视图；加密失败绝不回退到明文。"""
    engine = None
    try:
        if plaintext:
            if not main.startswith(SQLITE_HEADER) or len(main) < 100:
                raise SourceError("明文快照不是合法 SQLite 库；请重新导出数据库。")
            size = int.from_bytes(main[16:18], "big")
            size = 65536 if size == 1 else size
            if size < 512 or size > 65536 or size & (size - 1):
                raise SourceError("SQLite 页格式无效；请重新导出数据库。")
            decode = lambda page, number: page
        else:
            if os.name != "nt":
                raise SourceError("加密本地库仅支持 Windows；请在 Windows 上重试，教学测试须显式提供明文快照。")
            if main.startswith(SQLITE_HEADER):
                raise SourceError("当前文件是明文 SQLite；教学快照须显式设置 plaintext=true。")
            size = PAGE_SIZE
            if len(main) < size or len(main) % size:
                raise SourceError("加密数据库页不完整或格式不兼容；请重新复制完整数据库。")
            engine = BCryptAES(key)
            if platform == "wechat":
                decode = lambda page, number: _wechat_page(page, number, key, main[:16], engine)
            else:
                decode = lambda page, number: engine.decrypt(page)
        if len(main) < size or len(main) % size:
            raise SourceError("数据库文件不完整；请重新复制完整数据库。")
        pages = {i + 1: decode(main[i * size:(i + 1) * size], i + 1) for i in range(len(main) // size)}
        if not pages[1].startswith(SQLITE_HEADER):
            raise SourceError("钉钉密钥校验失败；请核对当前账号的 key 或 UID 与 salt。")
        count = len(pages)
        for number, db_size, page in committed_frames(wal, size):
            pages[number] = decode(page, number)
            if db_size:
                count = db_size
                pages = {n: value for n, value in pages.items() if n <= count}
        if any(n not in pages for n in range(1, count + 1)):
            raise SourceError("数据库日志缺少页面；请重新复制完整数据库与日志。")
        return b"".join(pages[n] for n in range(1, count + 1))
    finally:
        if engine is not None:
            engine.close()


@contextlib.contextmanager
def snapshot(path: Path, platform: str, key: bytes | None, plaintext=False):
    """临时目录内写明文，只读打开；正常及异常退出都清除副本。"""
    main, wal = _capture(path)
    decoded = rebuild(main, wal, platform, key, plaintext)
    with tempfile.TemporaryDirectory(prefix="noticehub-local-") as directory:
        target = Path(directory) / "snapshot.db"
        target.write_bytes(decoded)
        connection = sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            result = connection.execute("PRAGMA quick_check").fetchone()
            if not result or result[0] != "ok":
                raise SourceError("数据库完整性校验失败；请重新复制完整数据库。")
            yield connection
        finally:
            connection.close()
