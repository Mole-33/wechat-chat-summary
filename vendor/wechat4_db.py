# -*- coding: utf-8 -*-
"""wechatauto 数据库读取模块（微信 4.x）

通过读取微信本地 SQLCipher 加密数据库实现消息读取，不依赖 UI 自动化。

原理：
    1. 从微信配置文件（%APPDATA%/Tencent/xwechat/config/*.ini）定位数据目录；
    2. 从 Weixin.exe 进程内存中只读扫描 ``com.Tencent.WCDB.Config.Cipher``
       配置对象，提取每个数据库独立的 32 字节密钥（SQLCipher 4 格式，
       PBKDF2-HMAC-SHA512, 256000 迭代）；
    3. 按页解密数据库到临时目录（带缓存），再用标准 sqlite3 查询。

限制：
    - 微信必须处于登录状态（密钥存在于进程内存中，首次提取后本地缓存）；
    - 合并 -wal 时若微信正在 checkpoint，可能触发一次全量重建重试；
    - 仅支持读取，不支持发送。
"""

from __future__ import annotations

import ctypes
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import glob
import hashlib
import hmac as hmac_mod
import html
import io
import json
import mmap
import os
import queue
import re
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unicodedata
from ctypes import wintypes
from pathlib import Path
from typing import Dict, List, Optional, Tuple

_CIPHER_MODS = None


def _get_cipher_mods():
    """Lazy-load cryptography AES-CBC primitives off EXE cold-start critical path."""
    global _CIPHER_MODS
    if _CIPHER_MODS is None:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        _CIPHER_MODS = (Cipher, algorithms, modes)
    return _CIPHER_MODS


PAGE_SZ = 4096
RESERVE_SZ = 80  # IV(16) + HMAC(64)
_ZERO_RESERVE = b"\x00" * RESERVE_SZ
_SQLITE_MAGIC = b"SQLite format 3\x00"
_SMALL_DECRYPT_THRESHOLD = 2 * 1024 * 1024
_MSG_DB_RE = re.compile(r"^message[\\/](?:message(?:_\d+)?|msg_\d+)\.db$", re.IGNORECASE)
_ANY_MSG_DB_RE = re.compile(r"^message[\\/].*\.db$", re.IGNORECASE)
_BLOB_CTRL_RE = re.compile(r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f]+")
_GROUP_SENDER_PREFIX_RE = re.compile(r"^([A-Za-z0-9_@.\-]{3,128}):\r?\n")
_NON_SENDER_PREFIX_WORDS = frozenset({
    "todo", "note", "notes", "error", "warn", "warning", "info", "debug", "hint", "tip",
    "http", "https", "url", "link", "from", "cc", "fwd", "subject", "date", "time",
    "step", "example", "summary", "result", "output", "input", "status", "reason",
    "fix", "plan", "issue", "bug", "test", "update", "notice", "alert", "log",
})
_DATE_LIKE_PREFIX_RE = re.compile(r"^\d{2,4}[-./]\d{1,2}(?:[-./]\d{1,4})?$")
_COMPACT_COL_RE = re.compile(r"[^a-z0-9]")
_CDATA_RE = re.compile(r"^<!\[CDATA\[(.*)\]\]>$", re.S)
_APPMSG_BLOCK_RE = re.compile(r"<appmsg\b[^>]*>(.*)</appmsg>", re.S | re.I)
_REFERMSG_BLOCK_RE = re.compile(r"<refermsg\b[^>]*>(.*?)</refermsg>", re.S | re.I)
_IMG_MD5_RE = re.compile(rb'md5="([0-9a-fA-F]{32})"')
_XML_TAG_RES: Dict[str, re.Pattern] = {
    tag: re.compile(rf"<{tag}(?:\s[^>]*)?>(.*?)</{tag}>", re.S | re.I)
    for tag in (
        "type", "title", "des", "url", "displayname",
        "content", "totallen", "sourcedisplayname", "nickname", "desc",
    )
}
_FINDER_FEED_RE = re.compile(r"<finderFeed\b[^>]*>(.*?)</finderFeed>", re.S | re.I)
_FINDER_LIVE_RE = re.compile(r"<finderLive\b[^>]*>(.*?)</finderLive>", re.S | re.I)
_SUPPORTED_APPMSG_TYPES = frozenset({1, 4, 5, 6, 19, 24, 33, 36, 51, 53, 57, 63, 74, 87})
_TEXT_RICH_MSG_TYPES = frozenset({"文本", "引用回复", "链接", "文件", "聊天记录", "小程序", "群公告", "笔记"})


def _xml_tag_text(xml_text: str, tag: str) -> str:
    if not xml_text:
        return ""
    pat = _XML_TAG_RES.get(tag)
    if pat is None:
        pat = re.compile(rf"<{tag}(?:\s[^>]*)?>(.*?)</{tag}>", re.S | re.I)
    m = pat.search(xml_text)
    if not m:
        return ""
    val = m.group(1).strip()
    cdata = _CDATA_RE.match(val)
    if cdata:
        val = cdata.group(1)
    val = html.unescape(val).replace("\x00", "").strip()
    return val


def _format_file_size(raw_bytes: str) -> str:
    try:
        size = int(str(raw_bytes or "").strip())
    except ValueError:
        return ""
    if size <= 0:
        return ""
    if size >= 1024 * 1024 * 1024:
        return f"{size / (1024 ** 3):.1f} GB"
    if size >= 1024 * 1024:
        return f"{size / (1024 ** 2):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size} B"


def _parse_appmsg_xml(raw_xml: str) -> Tuple[str, str]:
    """Safely parse WeChat 4.x local_type=49 AppMsg XML into (type_label, readable_text)."""
    if not raw_xml:
        return "", ""
    if "<appmsg" not in raw_xml and "<appmsg" not in raw_xml[:4096].lower():
        return "", ""
    # Bound pathological huge merged-forward XML blobs to prevent catastrophic scanning.
    bounded = raw_xml[:262_144] if len(raw_xml) > 262_144 else raw_xml
    app_match = _APPMSG_BLOCK_RE.search(bounded)
    appmsg = app_match.group(1) if app_match else bounded
    raw_type = _xml_tag_text(appmsg, "type")
    try:
        app_type = int(raw_type) if raw_type else 0
    except ValueError:
        app_type = 0
    if app_type not in _SUPPORTED_APPMSG_TYPES:
        return "", ""
    title = _xml_tag_text(appmsg, "title")

    # 57: 引用回复 (quoted reply)
    if app_type == 57:
        if not title:
            return "", ""
        ref_match = _REFERMSG_BLOCK_RE.search(appmsg)
        ref_block = ref_match.group(1) if ref_match else ""
        ref_sender = " ".join(_xml_tag_text(ref_block, "displayname").split())
        ref_content = _xml_tag_text(ref_block, "content")
        if ref_content:
            _ref_u, ref_stripped = WeChatDB._split_group_sender_prefix(ref_content)
            if _ref_u:
                ref_content = ref_stripped.strip()
        if ref_content.startswith("<") or "<appmsg" in ref_content[:512].lower():
            nested_title = _xml_tag_text(ref_content, "title")
            if nested_title:
                ref_content = nested_title
            else:
                low_ref = ref_content[:512].lower()
                if "<img" in low_ref:
                    ref_content = "[图片]"
                elif "<voicemsg" in low_ref:
                    ref_content = "[语音]"
                elif "<videomsg" in low_ref:
                    ref_content = "[视频]"
                elif "<emoji" in low_ref:
                    ref_content = "[动画表情]"
                else:
                    ref_content = "[引用消息]"
        ref_content = " ".join(ref_content.split())
        if len(ref_content) > 60:
            ref_content = ref_content[:59] + "…"
        if ref_sender and ref_content:
            return "引用回复", f"{title} [引用 {ref_sender}: {ref_content}]"
        if ref_sender:
            return "引用回复", f"{title} [引用 {ref_sender}]"
        return "引用回复", title

    # 6, 74: 群文件分享 / 文件上传中
    if app_type in (6, 74) and title:
        size_label = _format_file_size(_xml_tag_text(appmsg, "totallen"))
        return "文件", f"[文件] {title}" + (f" ({size_label})" if size_label else "")

    # 51: 视频号动态 (<finderFeed>)
    if app_type == 51:
        fm = _FINDER_FEED_RE.search(appmsg)
        if fm:
            fblock = fm.group(1)
            fnick = " ".join(_xml_tag_text(fblock, "nickname").split())
            fdesc = " ".join(_xml_tag_text(fblock, "desc").split())[:100]
            if fnick or fdesc:
                head = f"视频号·{fnick}" if fnick else "视频号"
                return "链接", f"[{head}] {fdesc}" if fdesc else f"[{head}]"

    # 63: 视频号直播 (<finderLive>)
    if app_type == 63:
        lm = _FINDER_LIVE_RE.search(appmsg)
        lblock = lm.group(1) if lm else appmsg
        lnick = " ".join(_xml_tag_text(lblock, "nickname").split())
        ldesc = " ".join((_xml_tag_text(lblock, "desc") or title).split())[:100]
        if lnick or ldesc:
            head = f"视频号直播·{lnick}" if lnick else "视频号直播"
            return "链接", f"[{head}] {ldesc}" if ldesc else f"[{head}]"
        return "", ""

    # 53: 群接龙
    if app_type == 53 and title:
        return "文本", title

    # 4, 5, 51: 网页链接 / 公众号文章 / 视频号回退链接
    if app_type in (4, 5, 51):
        clean_title = " ".join(title.split())
        clean_url = _xml_tag_text(appmsg, "url").strip()[:300]
        if clean_title and clean_url:
            return "链接", f"[链接] {clean_title} ({clean_url})"
        if clean_title:
            des = _xml_tag_text(appmsg, "des")
            clean_des = " ".join(des.split())[:80]
            return "链接", f"[链接] {clean_title}" + (f" - {clean_des}" if clean_des and clean_des != clean_title else "")
        if clean_url:
            return "链接", f"[链接] {clean_url}"
        return "", ""

    # 19: 合并转发聊天记录
    if app_type == 19 and title:
        des = _xml_tag_text(appmsg, "des")
        preview_lines = [line.strip() for line in des.splitlines() if line.strip()][:2]
        snippet = " / ".join(preview_lines)[:120]
        return "聊天记录", f"[聊天记录] {title}" + (f"：{snippet}" if snippet else "")

    # 33, 36: 小程序
    if app_type in (33, 36) and title:
        src_name = " ".join(_xml_tag_text(appmsg, "sourcedisplayname").split())
        tag = f"小程序·{src_name}" if src_name else "小程序"
        return "小程序", f"[{tag}] {' '.join(title.split())}"

    # 24: 笔记, 87: 群公告
    if app_type in (24, 87):
        body = " ".join((title or _xml_tag_text(appmsg, "des")).split())[:160]
        if body:
            label = "群公告" if app_type == 87 else "笔记"
            return label, f"[{label}] {body}"
        return "", ""

    # 1: 纯文本 AppMsg
    if app_type == 1 and title:
        return "文本", title

    return "", ""
STAMP_VERSION = 4  # v4: 记录 WAL salt，安全区分 checkpoint 前后的 WAL 世代
CONFIG_CIPHER_NAME = b"com.Tencent.WCDB.Config.Cipher"
CONFIG_XOR_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)
HEX_LITERAL_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")

# 主密钥 cfg 提取(ReadWeixinKey-rev 同源, 每版本需重采锚点):
#   weixin.dll 特征码(sub_1803308D0 机器码前缀, 其后 4×movabs 立即数 = XOR 材料)
MASTER_DLL_PATTERN = bytes.fromhex(
    "83ec404889d64889cb0f57c00f1142100f11024c8bb1c8020000"
    "4883b9d0020000107209488b9bb8020000eb074881c3b8020000"
    "4d85f60f880a0200004983fe10736d4c89761048c746180f0000"
    "000f10030f110648b8"
)
MASTER_DLL_VERIFY = (b"488944242048b8", b"488944242848b8", b"488944243048b8")
CFG_LANDMARK = b"global_config"   # cfg 对象地标字符串(SSO 内联)
CFG_PTR_BACK = 0x138              # 地标前指针链回退偏移(版本敏感: 4.1.10.31=0x130)
CFG_OFFSET = 0x68                 # v18 → cfg 指针偏移(版本敏感)
CFG_DWORD_OFF = 0x40              # cfgDword(图片密钥派生源)
CFG_WXID_OFF = 0x48               # wxId std::string
CFG_CIPHER_OFF = 0x2B8            # dbKey 密文 std::string

MSG_TYPE_NAMES = {
    1: "文本",
    3: "图片",
    34: "语音",
    43: "视频",
    47: "动画表情",
    48: "位置",
    49: "文件/链接/卡片",
    50: "音视频通话",          # <voipmsg> 气泡（如「已拒绝」）
    10000: "系统消息",
    10002: "系统消息",         # 撤回/拍一拍等 sysmsg
    11000: "动画表情",         # 4.x 新版表情码（以复合码低 32 位出现，正文常为空）
    8594229559345: "红包",     # 红包卡片（0x7D100000031，get_moments 等场景会用）
}


class _MBI(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wintypes.DWORD),
        ("__alignment1", wintypes.DWORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wintypes.DWORD),
        ("Protect", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("__alignment2", wintypes.DWORD),
    ]


class _MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("th32ModuleID", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("GlblcntUsage", wintypes.DWORD),
        ("ProccntUsage", wintypes.DWORD),
        ("modBaseAddr", ctypes.c_void_p),
        ("modBaseSize", wintypes.DWORD),
        ("hModule", wintypes.HMODULE),
        ("szModule", ctypes.c_wchar * 256),
        ("szExePath", ctypes.c_wchar * 260),
    ]


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.OpenProcess.restype = wintypes.HANDLE
_k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.CloseHandle.restype = wintypes.BOOL
_k32.VirtualQueryEx.argtypes = [
    wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(_MBI), ctypes.c_size_t,
]
_k32.VirtualQueryEx.restype = ctypes.c_size_t
_k32.ReadProcessMemory.argtypes = [
    wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
    ctypes.POINTER(ctypes.c_size_t),
]
_k32.ReadProcessMemory.restype = wintypes.BOOL
_k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
_k32.Module32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)]
_k32.Module32FirstW.restype = wintypes.BOOL
_k32.Module32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)]
_k32.Module32NextW.restype = wintypes.BOOL


def _md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _is_malformed(exc) -> bool:
    """是否 SQLite "database disk image is malformed" 类库损坏（数据页损坏）。"""
    return isinstance(exc, sqlite3.DatabaseError) and "malformed" in str(exc).lower()


def _pbkdf2(passwd: bytes, salt: bytes, iters: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha512", passwd, salt, iters, dklen=32)


def _aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    Cipher, algorithms, modes = _get_cipher_mods()
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return dec.update(data) + dec.finalize()


def _split_key(key: bytes) -> Tuple[bytes, Optional[bytes]]:
    """拆分密钥形态：32 字节 = 标准裸 key（salt 用文件头前 16 字节）；
    48 字节 = SQLCipher 4 "Raw Key with Explicit Salt"（前 32B key + 后 16B salt，
    用于 cipher_plaintext_header_size 明文头模式）。返回 (enc_key, salt_or_None)。"""
    if len(key) == 48:
        return key[:32], key[32:]
    return key, None


def _verify_enc_key(
    enc_key: bytes,
    page1: bytes,
    salt: Optional[bytes] = None,
    *,
    precomputed_mac_key: Optional[bytes] = None,
) -> bool:
    """验证 enc_key 是否为 page1 的 SQLCipher 4 密钥。

    - enc_key 为 32 字节裸 key：默认用文件头前 16 字节作 salt（标准形式）；
    - enc_key 为 48 字节 key+salt：显式 salt 优先于文件头（明文头模式）；
    - 也允许单独传 salt 参数覆盖（供提取逻辑按 96hex 拆分尝试）。
    """
    if len(page1) < PAGE_SZ:
        return False
    if len(enc_key) == 48 and salt is None:
        enc_key, salt = enc_key[:32], enc_key[32:]
    if precomputed_mac_key is not None:
        mac_key = precomputed_mac_key
    else:
        if salt is None:
            salt = page1[:16]
        elif len(salt) != 16:
            return False
        mac_salt = bytes(b ^ 0x3A for b in salt)
        mac_key = _pbkdf2(enc_key, mac_salt, 2)
    hmac_data = page1[16: PAGE_SZ - RESERVE_SZ + 16]
    stored_hmac = page1[PAGE_SZ - 64: PAGE_SZ]
    hm = hmac_mod.new(mac_key, hmac_data, hashlib.sha512)
    hm.update(struct.pack("<I", 1))
    return hmac_mod.compare_digest(hm.digest(), stored_hmac)


def _sqlite_text_factory(data: bytes):
    """sqlite TEXT 列解码：合法 UTF-8 返回 str，否则原样返回 bytes（图片等二进制内容）"""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data


def _sqlite_ro_uri(path: str) -> str:
    """Build a percent-encoded SQLite read-only immutable URI safe for #, ?, and % in paths.

    Our decrypted working copies are private point-in-time snapshots whose WAL frames
    are already merged into the main file. ``immutable=1`` prevents SQLite from creating
    ``-shm``/``-wal`` sidecar files or taking Windows file locks when reading WAL-mode DBs.
    """
    return Path(path).resolve().as_uri() + "?mode=ro&immutable=1"


def _protobuf_fields(data: bytes) -> List[Tuple[int, int, object]]:
    """Decode the small protobuf subset used by chat_room.ext_buffer.

    Unknown or malformed input returns an empty list directly (without raising
    Python exceptions on plain text strings/blobs) so startup group listing
    avoids hundreds of thousands of exception frames.
    """
    if isinstance(data, memoryview):
        data = data.tobytes()
    if not isinstance(data, bytes):
        return []
    n = len(data)
    if n == 0:
        return []

    fields: List[Tuple[int, int, object]] = []
    position = 0
    while position < n:
        # Inline varint decode for key
        key = 0
        shift = 0
        while position < n and shift < 70:
            current = data[position]
            position += 1
            key |= (current & 0x7F) << shift
            if current < 0x80:
                break
            shift += 7
        else:
            return []
        field_number, wire_type = key >> 3, key & 0x07
        if field_number <= 0:
            return []
        if wire_type == 0:
            value = 0
            shift = 0
            while position < n and shift < 70:
                current = data[position]
                position += 1
                value |= (current & 0x7F) << shift
                if current < 0x80:
                    break
                shift += 7
            else:
                return []
        elif wire_type == 1:
            end = position + 8
            if end > n:
                return []
            value = data[position:end]
            position = end
        elif wire_type == 2:
            size = 0
            shift = 0
            while position < n and shift < 70:
                current = data[position]
                position += 1
                size |= (current & 0x7F) << shift
                if current < 0x80:
                    break
                shift += 7
            else:
                return []
            end = position + size
            if size < 0 or end > n:
                return []
            value = data[position:end]
            position = end
        elif wire_type == 5:
            end = position + 4
            if end > n:
                return []
            value = data[position:end]
            position = end
        else:
            return []
        fields.append((field_number, wire_type, value))
    return fields


_WECHAT_USERNAME_RE = re.compile(r"^[A-Za-z0-9_@.\-]{2,160}$")


def _chatroom_member_name_index(ext_buffer) -> Dict[str, str]:
    """Decode group members and their group-specific names from ext_buffer.

    WeChat 4.x releases have used both a flat repeated member list and an
    additional protobuf wrapper around that list.  Walk a small bounded depth
    instead of assuming that every member record is directly under the root.
    Blank group names are retained so callers can still join the username to
    ``contact.nick_name`` without ever falling back to the local remark.
    """
    members: Dict[str, str] = {}

    def decode_text(value) -> str:
        if isinstance(value, memoryview):
            value = value.tobytes()
        if not isinstance(value, bytes):
            return ""
        try:
            return value.decode("utf-8").replace("\x00", "").strip()
        except UnicodeDecodeError:
            return ""

    def visit(payload, depth: int) -> None:
        if depth > 4:
            return
        fields = _protobuf_fields(payload)
        if not fields:
            return
        username_raw = next(
            (item for number, kind, item in fields if number == 1 and kind == 2),
            b"",
        )
        username = decode_text(username_raw)
        matched_leaf = bool(username and _WECHAT_USERNAME_RE.fullmatch(username))
        if matched_leaf:
            display_raw = next(
                (item for number, kind, item in fields if number == 2 and kind == 2),
                b"",
            )
            display_name = decode_text(display_raw)
            previous = members.get(username, "")
            if username not in members or (display_name and not previous):
                members[username] = display_name
        for number, kind, value in fields:
            if kind == 2 and isinstance(value, (bytes, memoryview)):
                # Skip recursing into already-decoded UTF-8 leaf strings (username & display_name).
                if matched_leaf and number in (1, 2):
                    continue
                visit(value, depth + 1)

    visit(ext_buffer, 0)
    return members


def _chatroom_display_name_index(ext_buffer) -> Dict[str, str]:
    """Return only non-empty group-specific display names."""
    return {
        username: display_name
        for username, display_name in _chatroom_member_name_index(ext_buffer).items()
        if display_name
    }


# ---------------------------------------------------------------------------
# 主密钥 cfg 提取(ReadWeixinKey-rev 同源; 锚点每版本重采)
# ---------------------------------------------------------------------------
def _find_weixin_module(pid: int) -> Optional[Tuple[int, int, str]]:
    """返回 (模块基址, 模块大小, 路径); weixin.dll 为微信 4.x 主模块"""
    snap = _k32.CreateToolhelp32Snapshot(0x08 | 0x10, pid)
    if not snap or snap == -1 or snap == (1 << 64) - 1:
        return None
    try:
        me = _MODULEENTRY32W()
        me.dwSize = ctypes.sizeof(me)
        ok = _k32.Module32FirstW(snap, ctypes.byref(me))
        while ok:
            if me.szModule and me.szModule.lower() == "weixin.dll":
                return (me.modBaseAddr or 0), me.modBaseSize, me.szExePath
            me.dwSize = ctypes.sizeof(me)
            ok = _k32.Module32NextW(snap, ctypes.byref(me))
    finally:
        _k32.CloseHandle(snap)
    return None


def _extract_movabs_xor_key(dll_path: str) -> Optional[bytes]:
    """从 weixin.dll 特征码后提取 4×movabs 立即数拼接成 32 字节 XOR 材料（使用 mmap 零堆拷贝扫描）。

    特征码(sub_1803308D0 前缀)后紧跟 4 个 '48 b8 <imm64>' movabs 指令,
    立即数即主密钥的 XOR 材料。小版本通常不改此代码段, 大版本需重采。
    """
    try:
        with open(dll_path, "rb") as f:
            file_size = os.fstat(f.fileno()).st_size
            if file_size < len(MASTER_DLL_PATTERN):
                return None
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                hit = mm.find(MASTER_DLL_PATTERN)
                if hit < 0:
                    return None
                take = min(200, file_size - hit)
                chunk = mm[hit:hit + take]
    except (OSError, ValueError):
        return None
    hex_txt = chunk.hex()
    hex_txt = hex_txt[len(MASTER_DLL_PATTERN) * 2:]  # 丢弃特征码自身
    key = ""
    for vf in MASTER_DLL_VERIFY:
        if len(hex_txt) < 30 or hex_txt[16:30] != vf.decode():
            return None
        key += hex_txt[0:16]
        hex_txt = hex_txt[30:]
    if len(hex_txt) < 16:
        return None
    key += hex_txt[0:16]
    try:
        return bytes.fromhex(key)
    except ValueError:
        return None


def _read_remote_string(h, read, addr: int) -> str:
    """跨进程读 MSVC x64 std::string(SSO: size<=15 内联, 否则堆指针)"""
    sz_buf = read(addr + 16, 8)
    if not sz_buf:
        return ""
    size = struct.unpack_from("<Q", sz_buf)[0]
    if size <= 0 or size > 0x7FFFFFFF:
        return ""
    if size <= 15:
        data = read(addr, size)
    else:
        p_buf = read(addr, 8)
        if not p_buf:
            return ""
        data = read(struct.unpack_from("<Q", p_buf)[0], size)
    if not data:
        return ""
    return data[:size].decode("utf-8", "replace")


def _read_remote_bytes(h, read, addr: int) -> Optional[bytes]:
    """跨进程读字节缓冲(std::string 布局: data@+0, size@+16, cap@+24)"""
    sz_buf = read(addr + 16, 8)
    if not sz_buf:
        return None
    size = struct.unpack_from("<Q", sz_buf)[0]
    if size <= 0 or size > 0x400:
        return None
    cap_buf = read(addr + 24, 4)
    cap = struct.unpack_from("<I", cap_buf)[0] if cap_buf else 0
    if (cap | 0xF) == 0xF:
        data = read(addr, size)          # SSO 内联
    else:
        p_buf = read(addr, 8)
        if not p_buf:
            return None
        data = read(struct.unpack_from("<Q", p_buf)[0], size)
    if not data or len(data) != size:
        return None
    return data[:size]


def extract_master_key_from_cfg(pid: int) -> Optional[Tuple[str, int, str]]:
    """从 Weixin.exe 进程提取 (主密钥hex, cfgDword, wxId)。

    流程(ReadWeixinKey-rev 同源): 整块读 weixin.dll 映像 → 扫 global_config
    SSO 地标 → 指针链 cfg → 读 cfg+0x2B8 密文与 cfg+0x40 cfgDword →
    密文 XOR DLL movabs 材料得主密钥。锚点(CFG_PTR_BACK/CFG_OFFSET/特征码)
    每版本重采; 提取失败返回 None。
    """
    base, mod_size, dll_path = _find_weixin_module(pid) or (0, 0, "")
    if not base or not dll_path or mod_size <= 0 or mod_size >= 0x40000000:
        return None
    h = _k32.OpenProcess(0x0010 | 0x0400, False, pid)
    if not h:
        return None
    try:
        def read(addr: int, n: int):
            buf = ctypes.create_string_buffer(n)
            br = ctypes.c_size_t(0)
            if _k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, n, ctypes.byref(br)) and br.value:
                return ctypes.string_at(buf, br.value)
            return None

        # Reverse-scan committed readable regions in [base, base+mod_size) using one 4 MiB scratch buffer
        # instead of allocating 320-520 MB for the entire weixin.dll image (and tolerates guard pages).
        pos = -1
        landmark_len = len(CFG_LANDMARK)
        mod_end = base + mod_size
        regions: List[Tuple[int, int]] = []
        scan_addr = base
        while scan_addr < mod_end:
            mbi = _MBI()
            r = _k32.VirtualQueryEx(h, ctypes.c_void_p(scan_addr), ctypes.byref(mbi), ctypes.sizeof(mbi))
            if r == 0 or mbi.RegionSize <= 0:
                break
            reg_start = max(base, mbi.BaseAddress or 0)
            reg_end = min(mod_end, (mbi.BaseAddress or 0) + mbi.RegionSize)
            prot = mbi.Protect & 0xFF
            if (
                reg_end > reg_start
                and mbi.State == 0x1000
                and (prot & 0xE6)
                and not (mbi.Protect & 0x100)
            ):
                # CFG_LANDMARK lives in writable .data; prioritize writable regions (~15 MB)
                # before falling back to read-only/.text sections (~350-450 MB).
                regions.append((reg_start, reg_end - reg_start, bool(prot & 0xCC)))
            next_addr = (mbi.BaseAddress or 0) + mbi.RegionSize
            if next_addr <= scan_addr:
                break
            scan_addr = next_addr

        writable_regions = [(s, sz) for s, sz, is_w in reversed(regions) if is_w]
        readonly_regions = [(s, sz) for s, sz, is_w in reversed(regions) if not is_w]
        chunk_sz = 4 * 1024 * 1024
        overlap = 32
        scratch = bytearray(chunk_sz)
        for reg_start, reg_size in writable_regions + readonly_regions:
            if pos >= 0:
                break
            chunk_end_off = reg_size
            while chunk_end_off > 0 and pos < 0:
                chunk_start_off = max(0, chunk_end_off - chunk_sz)
                read_len = chunk_end_off - chunk_start_off
                br = ctypes.c_size_t(0)
                cbuf = (ctypes.c_char * read_len).from_buffer(scratch)
                ok = _k32.ReadProcessMemory(
                    h, ctypes.c_void_p(reg_start + chunk_start_off), cbuf, read_len, ctypes.byref(br),
                )
                if ok and br.value >= landmark_len:
                    nread = int(br.value)
                    chunk_base_rel = (reg_start + chunk_start_off) - base
                    search_end = nread
                    while search_end >= landmark_len:
                        idx = scratch.rfind(CFG_LANDMARK, 0, search_end)
                        if idx < 0:
                            break
                        cand_local = idx + 16
                        cand_rel = chunk_base_rel + cand_local
                        if (
                            cand_rel > 0
                            and (mod_size - cand_rel) % 8 == 0
                            and cand_local + 12 <= nread
                            and struct.unpack_from("<I", scratch, cand_local)[0] == landmark_len
                        ):
                            cap = struct.unpack_from("<I", scratch, cand_local + 8)[0]
                            if cap and (cap | 0xF) == 0xF:
                                pos = cand_rel
                                break
                        search_end = idx + landmark_len - 1
                if chunk_start_off == 0:
                    break
                chunk_end_off = chunk_start_off + overlap
        if pos < 0:
            return None
        # 指针链: v18 = *(base + pos - CFG_PTR_BACK); cfg = *(v18 + CFG_OFFSET)
        v18_buf = read(base + pos - CFG_PTR_BACK, 8)
        if not v18_buf:
            return None
        v18 = struct.unpack_from("<Q", v18_buf)[0]
        cfg_buf = read(v18 + CFG_OFFSET, 8)
        if not cfg_buf:
            return None
        cfg = struct.unpack_from("<Q", cfg_buf)[0]
        if not (0x10000 <= cfg < 0x800000000000):
            return None
        # cfgDword + wxId
        dw_buf = read(cfg + CFG_DWORD_OFF, 4)
        cfg_dword = struct.unpack_from("<I", dw_buf)[0] if dw_buf else 0
        wxid = _read_remote_string(h, read, cfg + CFG_WXID_OFF)
        # dbKey 密文
        cipher = _read_remote_bytes(h, read, cfg + CFG_CIPHER_OFF)
        if not cipher:
            return None
        material = _extract_movabs_xor_key(dll_path)
        if not material or len(material) != len(cipher):
            return None
        master = bytes(a ^ b for a, b in zip(cipher, material))
        return master.hex(), cfg_dword, wxid
    finally:
        _k32.CloseHandle(h)


def _decrypt_page(
    enc_key: bytes, page: bytes, pgno: int, *, aes_alg=None,
) -> bytes:
    Cipher, algorithms, modes = _get_cipher_mods()
    iv = page[PAGE_SZ - RESERVE_SZ: PAGE_SZ - RESERVE_SZ + 16]
    if aes_alg is None:
        raw_key = enc_key[:32] if len(enc_key) == 48 else enc_key
        aes_alg = algorithms.AES(raw_key)
    dec = Cipher(aes_alg, modes.CBC(iv)).decryptor()
    if pgno == 1:
        # 48 字节 key（key+salt）= cipher_plaintext_header_size 明文头模式：
        # 仅当页 1 前 16 字节不是加密 salt（即保留了明文头）时才原样保留；
        # 若前 16 字节等于 salt（标准 SQLCipher 库），须还原 SQLite magic 头。
        enc = page[16: PAGE_SZ - RESERVE_SZ]
        plain = dec.update(enc) + dec.finalize()
        prefix = page[:16] if (len(enc_key) == 48 and page[:16] != enc_key[32:48]) else _SQLITE_MAGIC
        return prefix + plain + _ZERO_RESERVE
    enc = page[: PAGE_SZ - RESERVE_SZ]
    plain = dec.update(enc) + dec.finalize()
    return plain + _ZERO_RESERVE


def _looks_like_text(t: str) -> bool:
    """判断解码结果是否像可读文本（**不要求包含中文**）。

    纯英文 / 纯数字 / URL / Emoji 消息同样需要还原，因此不再用「必须含中文」
    的粗暴门槛；改用可打印字符占比 + 控制/未分配类字符占比双重判定，避免把
    二进制噪声误判成文本。Cf（格式类，如 ZWJ）不计入噪声，否则 Emoji 组合
    序列（👨\u200d👩\u200d👧）会被误杀。
    """
    if not t:
        return False
    bad = 0
    printable = 0
    for ch in t:
        if ch in "\n\r\t":
            printable += 1
            continue
        if unicodedata.category(ch) in ("Cc", "Co", "Cs", "Cn"):
            bad += 1
        else:
            printable += 1
    if printable / len(t) < 0.7:
        return False
    return bad / len(t) <= 0.1


def _extract_text_from_blob(content: bytes) -> Optional[str]:
    """从微信消息容器头中还原 UTF-8 明文文本。

    微信 4.x 部分文本消息的 message_content 为「容器头(0x28 b5 2f fd...)
    + UTF-8 明文 + 尾部填充(\x01\x00...)」，多数消息明文从第 10 字节开始；
    长消息可能加密，无法还原返回 None。
    """
    def _try_off(off: int) -> Optional[str]:
        if off >= len(content):
            return None
        chunk = content[off:]
        if b"\x01\x00" in chunk:
            chunk = chunk.split(b"\x01\x00")[0]
        try:
            t = chunk.decode("utf-8")
        except UnicodeDecodeError:
            return None
        # 保留换行符(\n和\r)，删除其他控制字符
        t = _BLOB_CTRL_RE.sub("", t).strip()
        if not t:
            return None
        if not _looks_like_text(t):
            return None
        return t

    t = _try_off(10)
    if t:
        return t
    for off in range(0, min(16, len(content))):
        if off == 10:
            continue
        t = _try_off(off)
        if t:
            return t
    return None


_ZSTD_MODULE = None
_ZSTD_TLS = threading.local()


def _get_zstd_module():
    """惰性加载 zstd 模块，兼容 `zstandard` / `zstd` 两种包名。

    WeChat 4.x 长文本消息的 message_content 为 zstd 压缩帧；缺少该第三方
    库时无法解压（会退化为 `[类型]` 占位符）。此函数做了延迟导入 + 双包名
    兼容，缺失库时返回 None（由调用方决定如何兜底）。
    """
    global _ZSTD_MODULE
    if _ZSTD_MODULE is not None:
        return _ZSTD_MODULE or None
    for mod_name in ("zstandard", "zstd"):
        try:
            _ZSTD_MODULE = __import__(mod_name)
            return _ZSTD_MODULE
        except Exception:
            continue
    _ZSTD_MODULE = False
    return None


def _zstd_decompress(zstd, content: bytes) -> Optional[str]:
    """用线程局部复用的 zstd 解压器解压微信消息帧并解码 UTF-8，失败返回 None。"""
    if not content:
        return None
    try:
        if hasattr(zstd, "ZstdDecompressor"):
            cached_mod = getattr(_ZSTD_TLS, "mod", None)
            dctx = getattr(_ZSTD_TLS, "dctx", None)
            if dctx is None or cached_mod is not zstd:
                dctx = zstd.ZstdDecompressor()
                _ZSTD_TLS.mod = zstd
                _ZSTD_TLS.dctx = dctx
            try:
                decompressed = dctx.decompress(content, max_output_size=262_144)
            except Exception:
                # Frames whose full uncompressed payload exceeds 256 KiB (e.g. large type=19
                # merged forwards) still carry <appmsg><title>/<des> in the leading 256 KiB.
                with dctx.stream_reader(io.BytesIO(content)) as reader:
                    decompressed = reader.read(262_144)
        elif hasattr(zstd, "decompress"):
            decompressed = zstd.decompress(content)
            if decompressed and len(decompressed) > 262_144:
                decompressed = decompressed[:262_144]
        else:
            return None
        if not decompressed:
            return None
        text = decompressed.decode("utf-8", "ignore").strip()
        return text if text else None
    except Exception:
        return None



def _find_account_dirs(db_dir: str) -> List[str]:
    """列出 db_dir 下所有含 db_storage 子目录的账号目录。

    微信号目录不一定以 wxid_ 开头（如自定义微信号），这里只依赖
    db_storage 子目录的存在性判断。
    """
    out = []
    try:
        for name in os.listdir(db_dir):
            p = os.path.join(db_dir, name, "db_storage")
            if os.path.isdir(p):
                out.append(os.path.join(db_dir, name))
    except OSError:
        pass
    return sorted(out)


def _account_last_activity(account_dir: str) -> float:
    """Return newest DB mtime while tolerating live file creation/removal."""
    recent = 0.0
    storage = os.path.join(account_dir, "db_storage")
    try:
        walker = os.walk(storage)
        for root, _dirs, files in walker:
            for name in files:
                if not name.casefold().endswith((".db", ".db-wal")):
                    continue
                try:
                    recent = max(recent, os.path.getmtime(os.path.join(root, name)))
                except OSError:
                    continue
    except OSError:
        return recent
    return recent


class WeChatDB:
    """微信 4.x 本地数据库读取器"""

    def __init__(
        self,
        db_dir: Optional[str] = None,
        keys_file: Optional[str] = None,
        workdir: Optional[str] = None,
        account: Optional[str] = None,
        master_key: Optional[str] = None,
    ):
        self.db_dir = db_dir or auto_detect_db_dir()
        if not self.db_dir:
            raise RuntimeError("未找到微信数据库目录，请通过 db_dir 参数手动指定")
        self.account = account or self._pick_account()
        self.account_dir = os.path.join(self.db_dir, self.account)
        self.workdir = workdir or os.path.join(
            tempfile.gettempdir(), "wechatauto_db", self.account
        )
        self.keys_file = keys_file or os.path.join(self.workdir, "keys.json")
        self._keys: Dict[str, bytes] = {}
        self._db_files = self._collect_db_files()
        self.master_key: Optional[str] = None
        self.cfg_dword: Optional[int] = None
        self._load_or_extract_keys(master_key=master_key)

    # ------------------------------------------------------------------
    # 账号与数据库文件
    # ------------------------------------------------------------------
    def _pick_account(self) -> str:
        candidates = []
        for d in _find_account_dirs(self.db_dir):
            if os.path.isdir(os.path.join(d, "db_storage")):
                recent = _account_last_activity(d)
                candidates.append((recent, os.path.basename(d)))
        if not candidates:
            raise RuntimeError("未找到任何已登录账号的数据库")
        candidates.sort(reverse=True)
        return candidates[0][1]

    def _collect_db_files(self) -> List[Tuple[str, str, int]]:
        files = []
        base = os.path.join(self.account_dir, "db_storage")
        for root, _, names in os.walk(base):
            # migrate 目录下的 unspportmsg.db 是微信保留的未支持消息库，
            # 进程内存中不存在对应密钥、代码从不访问，排除以免误触发密钥提取
            if os.path.normcase(os.path.relpath(root, base)).startswith("migrate"):
                continue
            for name in names:
                lowered = name.casefold()
                if not lowered.endswith(".db") or lowered.endswith("-wal") or lowered.endswith("-shm"):
                    continue
                path = os.path.join(root, name)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    continue
                files.append((os.path.relpath(path, base), path, size))
        return files

    @property
    def wxid(self) -> str:
        """当前账号的微信号（去掉目录名末尾的 4 位哈希后缀）"""
        return re.sub(r"_\w{4}$", "", self.account)

    def get_self_info(self) -> dict:
        """当前登录账号的昵称等信息"""
        for rel, path, _ in self._db_files:
            if os.path.basename(path).casefold() != "contact.db":
                continue
            conn = self._open(rel)
            try:
                table = self._table_name(conn, "contact")
                columns = self._table_columns(conn, table) if table else set()
                username_col = self._pick_column(columns, "username", "user_name")
                if not table or not username_col:
                    continue
                nick_col = self._pick_column(columns, "nick_name", "nickname")
                remark_col = self._pick_column(columns, "remark")
                alias_col = self._pick_column(columns, "alias")
                nick_expr = (
                    f"{self._quote_identifier(nick_col)} AS nick_name"
                    if nick_col else "'' AS nick_name"
                )
                remark_expr = (
                    f"{self._quote_identifier(remark_col)} AS remark"
                    if remark_col else "'' AS remark"
                )
                username_q = self._quote_identifier(username_col)
                where = f"{username_q}=?"
                params = [self.wxid]
                if alias_col:
                    where += f" OR {self._quote_identifier(alias_col)}=?"
                    params.append(self.wxid)
                row = conn.execute(
                    f"SELECT {username_q} AS username, {nick_expr}, {remark_expr} "
                    f"FROM {self._quote_identifier(table)} WHERE {where} LIMIT 1",
                    tuple(params),
                ).fetchone()
            finally:
                conn.close()
            if row:
                return {"username": row[0], "nick_name": row[1], "remark": row[2]}
        return {"username": self.wxid, "nick_name": "", "remark": ""}

    # ------------------------------------------------------------------
    # 密钥提取
    # ------------------------------------------------------------------
    KDF_ITER = 256000  # 主密钥→库密钥 PBKDF2 迭代(微信魔改 WCDB, 实测确认)

    def _try_other_accounts(self) -> bool:
        """账号自愈：当前账号目录解不开时，改用同一主密钥能解开的其它账号目录。

        多账号机器上 `_pick_account()` 的“最近修改 .db”启发式可能选错账号：
        内存里提取到的主密钥属于**当前登录账号**，拿去解另一个账号的库会全部
        页1 HMAC 校验失败（表现为“已加载 0/N 个密钥”、`-N/N`）。
        这里用同一主密钥对其余账号目录重新派生/校验，选可用库最多的那个并
        切换过去。返回是否发生了切换。
        """
        try:
            dirs = [d for d in _find_account_dirs(self.db_dir)
                    if os.path.basename(d) != self.account]
        except Exception:
            return False
        if not dirs:
            return False

        master = self.master_key
        if not master:
            try:
                auto = self.extract_master_key()
            except Exception:
                auto = None
            if auto:
                master = auto[0]
                self.master_key = master
        if not master:
            return False

        def probe(acct: str):
            """在不动全局状态的前提下，试算某账号可用库数。"""
            acct_dir = os.path.join(self.db_dir, acct)
            workdir = os.path.join(tempfile.gettempdir(), "wechatauto_db", acct)
            keys_file = os.path.join(workdir, "keys.json")
            saved = (self.account, self.account_dir, self._db_files, self.workdir,
                     self.keys_file, self._keys)
            try:
                self.account, self.account_dir = acct, acct_dir
                self._db_files = self._collect_db_files()
                self.workdir, self.keys_file = workdir, keys_file
                self._keys = {}
                if os.path.exists(keys_file):     # 先用该账号已有缓存
                    try:
                        with open(keys_file, encoding="utf-8") as f:
                            for rel, hexkey in json.load(f).items():
                                try:
                                    self._keys[rel] = bytes.fromhex(hexkey)
                                except ValueError:
                                    pass
                    except Exception:
                        pass
                if not any(self._key_works(rel) for rel, _, _ in self._db_files):
                    self._keys.update(self.derive_keys_from_master(master))
                ok = sum(1 for rel, _, _ in self._db_files if self._key_works(rel))
                return ok, dict(self._keys), list(self._db_files), workdir, keys_file
            except Exception:
                return 0, {}, [], workdir, keys_file
            finally:
                (self.account, self.account_dir, self._db_files, self.workdir,
                 self.keys_file, self._keys) = saved

        cur_ok = sum(1 for rel, _, _ in self._db_files if self._key_works(rel))
        best = None
        for d in dirs:
            ok, keys, files, workdir, keys_file = probe(os.path.basename(d))
            if ok and (best is None or ok > best[0]):
                best = (ok, os.path.basename(d), keys, files, workdir, keys_file)
        if best is None or best[0] <= cur_ok:
            return False

        ok, acct, keys, files, workdir, keys_file = best
        self.account = acct
        self.account_dir = os.path.join(self.db_dir, acct)
        self._keys, self._db_files = keys, files
        self.workdir, self.keys_file = workdir, keys_file
        try:
            os.makedirs(self.workdir, exist_ok=True)
            self._save_keys()
        except Exception:
            pass
        print("[wechatauto] 已自动切换账号目录: %s（%d 个库可用密钥）" % (acct, ok),
              file=sys.stderr)
        return True

    def _load_or_extract_keys(self, master_key: Optional[str] = None) -> None:
        """加载/提取密钥, 五层优先级:

        1. 显式 master_key(构造参数) → 主密钥派生;
        2. 本地缓存 keys.json(已验证);
        3. Config.Cipher 内存扫描(4.1+ 主路径);
        4. cfg 自动提取(老版本回退);
        5. 密钥提取(最终回退)。

        派生/扫描结果均经 SQLCipher4 页1 HMAC 强校验, 零误报。
        """
        if master_key:
            self._keys.update(self.derive_keys_from_master(master_key))
            self.master_key = master_key
            self.cfg_dword = None
            self._save_keys()
        else:
            self.master_key = None
            self.cfg_dword = None
            
            # 优先级1: 尝试已保存的密钥——多位置合并（稳定副本 > 工作缓存 > .bak >
            # 其它账号缓存），全部经页1 HMAC 校验，只保留真能用的
            cache_paths = []
            sf = self._stable_key_file()
            if sf:
                cache_paths.append(sf)
            cache_paths += [self.keys_file, self.keys_file + ".bak"]
            try:
                for other in _find_account_dirs(self.db_dir):
                    oa = os.path.basename(other)
                    if oa != self.account:
                        cache_paths.append(os.path.join(
                            tempfile.gettempdir(), "wechatauto_db", oa, "keys.json"))
            except Exception:
                pass
            for cp in cache_paths:
                if not os.path.exists(cp):
                    continue
                for rel, key in self._load_key_cache(cp).items():
                    self._keys.setdefault(rel, key)
            # 只保留能通过页1 校验的（丢弃错账号/陈旧条目）
            if self._keys:
                self._keys = {rel: k for rel, k in self._keys.items()
                              if self._key_works(rel)}
            
            missing = [
                rel for rel, path, _ in self._db_files
                if rel not in self._keys or not self._key_works(rel)
            ]
            
            # 优先级2: Config.Cipher 内存扫描(4.1+ 主路径)
            if missing:
                extracted = self.extract_keys()
                self._keys.update(extracted)
                self._save_keys()
            
            # 尝试提取cfg_dword用于图片密钥派生
            if self.cfg_dword is None:
                auto = self.extract_master_key()
                if auto:
                    _, cfg_dword, _ = auto
                    self.cfg_dword = cfg_dword
            
            missing = [
                rel for rel, path, _ in self._db_files
                if rel not in self._keys or not self._key_works(rel)
            ]
            
            # 优先级3: cfg 自动提取(老版本回退)
            # 注意：cfg 路径在微信 4.1.13+ 会返回**不可信的主密钥**（v1.1.9 起已把
            # Config.Cipher 内存扫描提为主路径，此处仅作老版本回退）。若它一把库都
            # 复现不出来，要明确告警，而不是静默当成成功。
            if missing:
                auto = self.extract_master_key()
                if auto:
                    master, cfg_dword, _ = auto
                    derived = self.derive_keys_from_master(master)
                    self.cfg_dword = cfg_dword
                    if derived:
                        self.master_key = master
                        self._keys.update(derived)
                        self._save_keys()
                    else:
                        import sys as _sys
                        print(
                            "[wechatauto] 提示: cfg 主密钥无法复现任何库密钥"
                            "（微信 4.1.13+ 已知问题，cfg 路径已不可信）。当前依赖 "
                            "Config.Cipher 内存扫描；若扫描也失败，请运行 "
                            "python -m wechatauto.diagnose_keys",
                            file=_sys.stderr,
                        )
        def _still_now():
            return [rel for rel, _, _ in self._db_files if not self._key_works(rel)]

        still = _still_now()
        # 账号自愈（第一步，便宜）：先试其它账号目录已有的缓存/主密钥派生
        if still and self._try_other_accounts():
            still = _still_now()
        if still:
            # 账号自愈（第二步，彻底）：一次内存扫描收集候选密钥材料，对**每个账号
            # 目录**分别做 HMAC 打分，选能解开的那一个——不再依赖 mtime 启发式，
            # 从根上解决“微信每次更新后重写 .db → 选错账号 → 0 密钥”。
            try:
                cands = self._all_key_candidates()
            except Exception:
                cands = set()
            if cands and self._select_account_by_keys(cands):
                still = _still_now()
        if still:
            import sys as _sys
            total = len(self._db_files)
            print(
                "[wechatauto] 警告: 以下库无可用密钥，无法解密: %s"
                % ", ".join(still),
                file=_sys.stderr,
            )
            print(
                "[wechatauto] 已加载 %d/%d 个密钥 (缓存: %s)。请确认微信已登录，"
                "可运行 python -m wechatauto.diagnose_keys 排查"
                % (total - len(still), total, self.keys_file),
                file=_sys.stderr,
            )
            try:
                accounts = sorted(os.path.basename(d)
                                  for d in _find_account_dirs(self.db_dir))
            except Exception:
                accounts = []
            if len(accounts) > 1:
                print(
                    "[wechatauto]  >> 检测到多个微信账号目录: %s；当前使用: %s。"
                    "若仍报错，请用 WeChatDB(account=\"当前登录账号\") 显式指定"
                    % (", ".join(accounts), self.account),
                    file=_sys.stderr,
                )
        self.unkeyed = still

    def derive_keys_from_master(self, master_hex: str) -> Dict[str, bytes]:
        """主密钥派生逐库密钥: PBKDF2-HMAC-SHA512(主密钥, 库头salt, KDF_ITER)。

        微信 4.x 为单一主密钥 + 每库随机 salt 派生独立库密钥(SQLCipher4
        passphrase 语义)。仅返回通过页1 HMAC 校验的派生密钥。
        """
        try:
            master = bytes.fromhex(master_hex)
        except ValueError:
            raise ValueError("主密钥必须为 64 位 hex 字符串")
        if len(master) != 32:
            raise ValueError("主密钥必须为 32 字节(64 位 hex)")
        keys: Dict[str, bytes] = {}
        for rel, path, _ in self._db_files:
            try:
                with open(path, "rb") as f:
                    page1 = f.read(PAGE_SZ)
            except OSError:
                continue
            if len(page1) < PAGE_SZ:
                continue
            derived = _pbkdf2(master, page1[:16], self.KDF_ITER)
            if _verify_enc_key(derived, page1):
                keys[rel] = derived
        return keys

    def extract_master_key(self) -> Optional[Tuple[str, int, str]]:
        """从 Weixin.exe 进程 cfg 自动提取 (主密钥hex, cfgDword, wxId)。

        遍历微信进程调 extract_master_key_from_cfg; 主密钥可离线派生全部库。
        微信未运行或锚点漂移(版本变更)时返回 None, 由调用方回退。
        """
        pids = self._find_weixin_pids()
        for pid in pids:
            got = extract_master_key_from_cfg(pid)
            if got:
                return got
        return None

    def _key_works(self, rel: str) -> bool:
        key = self._keys.get(rel)
        if not key:
            return False
        path = self._db_path(rel)
        try:
            with open(path, "rb") as f:
                page1 = f.read(PAGE_SZ)
        except OSError:
            return False
        return _verify_enc_key(key, page1)

    def _db_path(self, rel: str) -> str:
        for r, path, _ in self._db_files:
            if r == rel:
                return path
        raise KeyError(rel)

    def extract_keys(self, *, required_rels=None) -> Dict[str, bytes]:
        """从 Weixin.exe 进程内存扫描 Config.Cipher 对象，提取各库密钥。

        传入 ``required_rels`` 时，一旦关键库（如联系人、会话与消息分片）全部命中，
        即提前结束扫描，不再遍历其余辅助子进程。
        """
        pids = self._find_weixin_pids()
        if not pids:
            raise RuntimeError("未检测到 Weixin.exe，请先登录微信再运行")
        required_set = set(required_rels) if required_rels else None
        keys: Dict[str, bytes] = {}
        tested: set = set()
        for pid in pids:
            if required_set is not None:
                found = self._extract_keys_pid(
                    pid, tested, required_rels=required_set - set(keys),
                )
            else:
                found = self._extract_keys_pid(pid, tested)
            keys.update(found)
            if required_set is not None and required_set.issubset(keys):
                break
            if len(keys) >= len(self._db_files):
                break
        return keys

    def _collect_key_candidates(self, pid: int, seen: set) -> set:
        """收集候选密钥材料（**不做账号校验**）：{(cand, salt_or_None), ...}

        与 `_extract_keys_pid` 的区别：这里只负责“找出可能是密钥的 32 字节
        （或 32+16 带显式 salt）”，校验交给调用方对**每个账号目录**分别做。
        原因：内存里的密钥属于**当前登录账号**，只有对正确的账号目录才能通过
        页1 HMAC；这样账号选择由密码学校验决定，不再依赖“最近修改 .db”启发式
        （微信每次更新会重写 .db，mtime 全变 → 启发式会选错账号 → 0 密钥）。
        """
        h = _k32.OpenProcess(0x0010 | 0x0400, False, pid)
        if not h:
            return set()
        out: set = set()
        try:
            def read(addr: int, n: int):
                buf = ctypes.create_string_buffer(n)
                br = ctypes.c_size_t(0)
                if _k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, n,
                                          ctypes.byref(br)) and br.value:
                    return ctypes.string_at(buf, br.value)
                return None

            needles = self._find_bytes(h, read, CONFIG_CIPHER_NAME)
            needle_set = set(needles)
            pairs = [
                struct.pack("<Q", addr) + struct.pack("<Q", len(CONFIG_CIPHER_NAME))
                for addr in needles
            ]
            pair_hits = self._find_bytes_multi(h, read, pairs)
            for pair in pairs:
                for qaddr in pair_hits.get(pair, ()):
                    node = read(qaddr - 0x10, 0x50)
                    if not node or len(node) < 0x40:
                        continue
                    if struct.unpack_from("<Q", node, 0x10)[0] not in needle_set:
                        continue
                    if struct.unpack_from("<Q", node, 0x18)[0] != len(CONFIG_CIPHER_NAME):
                        continue
                    config_ptr = struct.unpack_from("<Q", node, 0x28)[0]
                    if not (0x10000 <= config_ptr < 0x800000000000):
                        continue
                    obj = read(config_ptr + 0x88, 0x28)
                    if not obj or len(obj) < 0x18:
                        continue
                    data_ptr = struct.unpack_from("<Q", obj, 0x8)[0]
                    data_len = struct.unpack_from("<Q", obj, 0x10)[0]
                    if not (0 < data_len <= 1024 and 0x10000 <= data_ptr < 0x800000000000):
                        continue
                    blob = read(data_ptr, int(data_len))
                    if not blob or len(blob) != data_len:
                        continue
                    decoded = bytes(
                        v ^ CONFIG_XOR_MASK[i % len(CONFIG_XOR_MASK)]
                        for i, v in enumerate(blob)
                    )
                    for m in HEX_LITERAL_RE.finditer(decoded):
                        run = m.group(1).decode().lower()
                        starts = [0]
                        if len(run) > 96:
                            starts += list(range(0, len(run) - 63, 32))
                            starts.append(len(run) - 64)
                        for s in dict.fromkeys(starts):
                            if s + 64 > len(run):
                                continue
                            cand = bytes.fromhex(run[s:s + 64])
                            if cand in seen or not self._probable_key(cand):
                                continue
                            seen.add(cand)
                            out.add((cand, None))
                            if s + 96 <= len(run):
                                out.add((cand, bytes.fromhex(run[s + 64: s + 96])))
        finally:
            _k32.CloseHandle(h)
        return out

    def _all_key_candidates(self) -> set:
        """一次内存扫描，收集所有候选密钥材料（与账号无关）。"""
        seen: set = set()
        out: set = set()
        for pid in self._find_weixin_pids():
            try:
                out |= self._collect_key_candidates(pid, seen)
            except Exception:
                continue
        return out

    def _read_db_page1_cache(self) -> Dict[str, bytes]:
        """Read page 1 of every discovered database once per key-matching pass."""
        pages: Dict[str, bytes] = {}
        for rel, path, _ in self._db_files:
            try:
                with open(path, "rb") as f:
                    page1 = f.read(PAGE_SZ)
                if len(page1) >= PAGE_SZ:
                    pages[rel] = page1
            except OSError:
                continue
        return pages

    def _keys_from_candidates(self, cands) -> Dict[str, bytes]:
        """把候选材料对**当前 self._db_files** 逐个 HMAC 校验，返回可用密钥。"""
        keys: Dict[str, bytes] = {}
        page1_cache = self._read_db_page1_cache()
        salt_index: Dict[bytes, List[str]] = {}
        for rel, page1 in page1_cache.items():
            salt_index.setdefault(page1[:16], []).append(rel)
        for cand, salt in cands:
            if len(keys) >= len(page1_cache):
                break
            precomputed = (
                _pbkdf2(cand, bytes(b ^ 0x3A for b in salt), 2)
                if salt is not None and len(salt) == 16
                else None
            )
            ordered_rels = list(salt_index.get(salt, ())) if salt is not None else []
            if ordered_rels:
                matched = False
                for rel in ordered_rels:
                    if rel in keys:
                        continue
                    if _verify_enc_key(cand, page1_cache[rel], salt=salt, precomputed_mac_key=precomputed):
                        keys[rel] = cand + (salt or b"")
                        matched = True
                        break
                if matched:
                    continue
            for rel, page1 in page1_cache.items():
                if rel in keys:
                    continue
                if _verify_enc_key(cand, page1, salt=salt, precomputed_mac_key=precomputed):
                    keys[rel] = cand + (salt or b"")
                    break
        return keys

    def _select_account_by_keys(self, cands) -> bool:
        """用候选密钥给每个账号目录打分，选可用库最多的那个并切换。

        这是“微信更新后选错账号”的根除手段：不再看 mtime，而看**能不能解开**。
        返回是否发生了切换/改善。
        """
        if not cands:
            return False
        best = None
        try:
            dirs = _find_account_dirs(self.db_dir)
        except Exception:
            return False
        for d in dirs:
            acct = os.path.basename(d)
            saved = (self.account, self.account_dir, self._db_files, self.workdir,
                     self.keys_file, self._keys)
            try:
                self.account, self.account_dir = acct, d
                self.workdir = os.path.join(tempfile.gettempdir(), "wechatauto_db", acct)
                self.keys_file = os.path.join(self.workdir, "keys.json")
                self._db_files = self._collect_db_files()
                if not self._db_files:
                    continue
                merged = {}
                if self.master_key:
                    try:
                        merged.update(self.derive_keys_from_master(self.master_key))
                    except Exception:
                        pass
                merged.update(self._keys_from_candidates(cands))
                ok = len(merged)
                if ok and (best is None or ok > best[0]):
                    best = (ok, acct, merged, list(self._db_files))
            except Exception:
                continue
            finally:
                (self.account, self.account_dir, self._db_files, self.workdir,
                 self.keys_file, self._keys) = saved
        if best is None:
            return False
        cur = sum(1 for rel, _, _ in self._db_files if self._key_works(rel))
        if best[0] <= cur:
            return False
        ok, acct, keys, files = best
        self.account = acct
        self.account_dir = os.path.join(self.db_dir, acct)
        self._keys, self._db_files = keys, files
        self.workdir = os.path.join(tempfile.gettempdir(), "wechatauto_db", acct)
        self.keys_file = os.path.join(self.workdir, "keys.json")
        try:
            os.makedirs(self.workdir, exist_ok=True)
            self._save_keys()
        except Exception:
            pass
        print("[wechatauto] 已按密钥校验选定账号目录: %s（%d/%d 个库可用密钥）"
              % (acct, ok, len(files)), file=sys.stderr)
        return True

    def _find_weixin_pids(self) -> List[int]:
        try:
            import psutil

            scored: List[Tuple[int, int]] = []
            for proc in psutil.process_iter(["pid", "name", "memory_info"]):
                if (proc.info.get("name") or "").lower() != "weixin.exe":
                    continue
                pid = proc.info.get("pid")
                if not pid:
                    continue
                mem = proc.info.get("memory_info")
                rss = int(getattr(mem, "rss", 0) or 0) if mem is not None else 0
                scored.append((rss, int(pid)))
            if scored:
                # 微信主进程（加载 weixin.dll 与 SQLCipher 密钥）工作集远大于辅助子进程，
                # 按内存降序扫描可第一时间命中密钥并提前结束。
                scored.sort(reverse=True)
                return [pid for _, pid in scored]
        except Exception:
            pass

        import subprocess

        try:
            r = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq Weixin.exe", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, encoding="gbk", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            return []
        # 中文 Windows 的 tasklist 输出是 GBK：不显式指定编码时，UTF-8 模式
        # （-X utf8 / PYTHONUTF8=1）下解码失败会让 stdout 变成 None，
        # “取密钥”这一步就会以 AttributeError 收场（已实测复现）。
        pids = []
        for line in (r.stdout or "").strip().splitlines():
            parts = line.strip('"').split('","')
            if len(parts) >= 2 and parts[1].isdigit():
                pids.append(int(parts[1]))
        return pids

    def _extract_keys_pid(self, pid: int, tested: set, *, required_rels=None) -> Dict[str, bytes]:
        h = _k32.OpenProcess(0x0010 | 0x0400, False, pid)
        if not h:
            return {}
        try:
            def read(addr: int, n: int):
                buf = ctypes.create_string_buffer(n)
                br = ctypes.c_size_t(0)
                if _k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, n, ctypes.byref(br)) and br.value:
                    return ctypes.string_at(buf, br.value)
                return None

            page1_cache = self._read_db_page1_cache()
            if not page1_cache:
                return {}
            required_set = (
                {rel for rel in required_rels if rel in page1_cache}
                if required_rels is not None else None
            )
            if required_set is not None and not required_set:
                return {}
            salt_index: Dict[bytes, List[str]] = {}
            for rel, page1 in page1_cache.items():
                salt_index.setdefault(page1[:16], []).append(rel)
            has_weixin_dll = _find_weixin_module(pid) is not None
            needles = self._find_bytes(
                h, read, CONFIG_CIPHER_NAME, fallback_non_private=has_weixin_dll,
            )
            if not needles:
                return {}
            needle_set = set(needles)
            pairs = [
                struct.pack("<Q", addr) + struct.pack("<Q", len(CONFIG_CIPHER_NAME))
                for addr in needles
            ]
            pair_hits = self._find_bytes_multi(
                h, read, pairs, fallback_non_private=has_weixin_dll,
            )
            keys: Dict[str, bytes] = {}

            def _enough() -> bool:
                if required_set is not None:
                    return required_set.issubset(keys)
                return len(keys) >= len(page1_cache)

            for pair in pairs:
                if _enough():
                    break
                for qaddr in pair_hits.get(pair, ()):
                    if _enough():
                        break
                    node = read(qaddr - 0x10, 0x50)
                    if not node or len(node) < 0x40:
                        continue
                    if struct.unpack_from("<Q", node, 0x10)[0] not in needle_set:
                        continue
                    if struct.unpack_from("<Q", node, 0x18)[0] != len(CONFIG_CIPHER_NAME):
                        continue
                    config_ptr = struct.unpack_from("<Q", node, 0x28)[0]
                    if not (0x10000 <= config_ptr < 0x800000000000):
                        continue
                    obj = read(config_ptr + 0x88, 0x28)
                    if not obj or len(obj) < 0x18:
                        continue
                    data_ptr = struct.unpack_from("<Q", obj, 0x8)[0]
                    data_len = struct.unpack_from("<Q", obj, 0x10)[0]
                    if not (0 < data_len <= 1024 and 0x10000 <= data_ptr < 0x800000000000):
                        continue
                    blob = read(data_ptr, int(data_len))
                    if not blob or len(blob) != data_len:
                        continue
                    decoded = bytes(
                        v ^ CONFIG_XOR_MASK[i % len(CONFIG_XOR_MASK)]
                        for i, v in enumerate(blob)
                    )
                    for m in HEX_LITERAL_RE.finditer(decoded):
                        run = m.group(1).decode().lower()
                        starts = [0]
                        if len(run) > 96:
                            starts += list(range(0, len(run) - 63, 32))
                            starts.append(len(run) - 64)
                        for s in dict.fromkeys(starts):
                            if s + 64 > len(run):
                                continue
                            cand = bytes.fromhex(run[s:s + 64])
                            explicit = bytes.fromhex(run[s + 64: s + 96]) if s + 96 <= len(run) else None
                            dedup_key = (cand, explicit)
                            if dedup_key in tested or not self._probable_key(cand):
                                continue
                            tested.add(dedup_key)
                            # 96hex 形式：后 32 hex 是显式 salt（Raw Key with
                            # Explicit Salt）。先按文件头 salt O(1) 精准命中，再兜底全量验证。
                            matched_rel = False
                            if explicit is not None:
                                explicit_mac_key = _pbkdf2(
                                    cand, bytes(b ^ 0x3A for b in explicit), 2
                                )
                                for rel in salt_index.get(explicit, ()):
                                    if rel in keys:
                                        continue
                                    if _verify_enc_key(
                                        cand, page1_cache[rel], precomputed_mac_key=explicit_mac_key,
                                    ):
                                        keys[rel] = cand
                                        matched_rel = True
                                        break
                            else:
                                explicit_mac_key = None
                            if matched_rel:
                                continue
                            for rel, page1 in page1_cache.items():
                                if rel in keys:
                                    continue
                                if _verify_enc_key(cand, page1, salt=None):
                                    keys[rel] = cand
                                    matched_rel = True
                                    break
                            if not matched_rel and explicit is not None:
                                for rel, page1 in page1_cache.items():
                                    if rel in keys:
                                        continue
                                    if _verify_enc_key(
                                        cand, page1, salt=explicit,
                                        precomputed_mac_key=explicit_mac_key,
                                    ):
                                        keys[rel] = cand + explicit
                                        break
        finally:
            _k32.CloseHandle(h)
        return keys

    @staticmethod
    def _probable_key(b: bytes) -> bool:
        return (
            len(b) == 32
            and len(set(b)) >= 15
            and b not in {b"\x00" * 32, b"\xff" * 32}
        )

    @staticmethod
    def _find_bytes_multi(
        h, read, needles: List[bytes], *, fallback_non_private: bool = True,
    ) -> Dict[bytes, List[int]]:
        """Scan process memory in bounded 8 MiB streaming chunks with O(Heap) common-suffix fast path."""
        unique = list(dict.fromkeys(n for n in needles if n))
        if not unique:
            return {}

        max_len = max(len(n) for n in unique)
        overlap = max(0, max_len - 1)
        chunk_sz = 8 * 1024 * 1024
        # Fast-path for Pass 2: all needles are 16-byte (ptr_u64 + fixed_len_u64) sharing the same 8-byte suffix.
        # Keying by unpacked uint64 avoids ~1M+ temporary bytes slices per scan on false positives.
        shared_suffix = None
        prefix_u64_to_needle: Dict[int, bytes] = {}
        suffix_step = 1
        if len(unique) >= 4 and all(len(n) == 16 for n in unique):
            cand_suffix = unique[0][8:]
            if all(n[8:] == cand_suffix for n in unique):
                shared_suffix = cand_suffix
                prefix_u64_to_needle = {struct.unpack_from("<Q", n, 0)[0]: n for n in unique}
                # If cand_suffix has no proper prefix equal to its suffix (e.g. int64(30)), advance full 8 bytes.
                has_self_overlap = any(
                    cand_suffix.startswith(cand_suffix[k:]) for k in range(1, len(cand_suffix))
                )
                suffix_step = 1 if has_self_overlap else len(cand_suffix)

        # Reuse one 8 MiB scratch buffer for ReadProcessMemory to avoid 256-512 MB per-region allocations.
        scratch = bytearray(chunk_sz) if h else None

        def _read_chunk(addr: int, size: int):
            if scratch is not None and size <= chunk_sz:
                br = ctypes.c_size_t(0)
                cbuf = (ctypes.c_char * size).from_buffer(scratch)
                if _k32.ReadProcessMemory(h, ctypes.c_void_p(addr), cbuf, size, ctypes.byref(br)) and br.value:
                    return scratch, int(br.value)
                return None, 0
            data = read(addr, size)
            if not data:
                return None, 0
            return data, len(data)

        def scan(private_only: bool) -> Dict[bytes, List[int]]:
            hits: Dict[bytes, List[int]] = {n: [] for n in unique}
            addr = 0
            while True:
                mbi = _MBI()
                r = _k32.VirtualQueryEx(
                    h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi),
                )
                if r == 0 or mbi.RegionSize <= 0:
                    break
                region_base = mbi.BaseAddress or 0
                region_size = mbi.RegionSize
                if (
                    mbi.State == 0x1000
                    and (not private_only or mbi.Type == 0x20000)  # MEM_PRIVATE
                    and (mbi.Protect & 0xFF) & 0xE6
                    and not (mbi.Protect & 0x100)
                    and 0 < region_size < 0x40000000
                ):
                    offset = 0
                    while offset < region_size:
                        to_read = min(chunk_sz, region_size - offset)
                        buf, nread = _read_chunk(region_base + offset, to_read)
                        if not buf or nread <= 0:
                            offset += to_read
                            continue
                        chunk_base = region_base + offset
                        # A needle of length L starting at local pos < (max_len - L) already ended
                        # inside the previous chunk; starting at (max_len - L) captures every
                        # cross-chunk straddling hit with zero duplicates.
                        if shared_suffix is not None:
                            pos = 8
                            unpack_u64 = struct.unpack_from
                            while True:
                                pos = buf.find(shared_suffix, pos, nread)
                                if pos < 0:
                                    break
                                hit_pos = pos - 8
                                matched = prefix_u64_to_needle.get(unpack_u64("<Q", buf, hit_pos)[0])
                                if matched is not None:
                                    hits[matched].append(chunk_base + hit_pos)
                                pos += suffix_step
                        else:
                            for needle in unique:
                                min_pos = (max_len - len(needle)) if offset > 0 else 0
                                pos = min_pos
                                bucket = hits[needle]
                                while True:
                                    pos = buf.find(needle, pos, nread)
                                    if pos < 0:
                                        break
                                    bucket.append(chunk_base + pos)
                                    pos += 1
                        if offset + nread >= region_size:
                            break
                        step = max(1, nread - overlap)
                        offset += step
                addr = region_base + region_size
            return hits

        private_hits = scan(private_only=True)
        if any(private_hits.values()) or not fallback_non_private:
            return private_hits
        return scan(private_only=False)

    @classmethod
    def _find_bytes(
        cls, h, read, needle: bytes, *, fallback_non_private: bool = True,
    ) -> List[int]:
        # Config.Cipher 对象及引用位于进程私有堆。优先跳过庞大的 DLL 映像和
        # 数据库映射；极少数版本若私有区未命中，仅对主进程回退全区域扫描。
        return cls._find_bytes_multi(
            h, read, [needle], fallback_non_private=fallback_non_private,
        ).get(needle, [])

    def _stable_key_dirs(self) -> List[str]:
        """稳定密钥副本目录（不随 TEMP 清理而丢失）。

        TEMP 被清理/重置后密钥缓存就没了，而微信更新**不会重新加密 DB**，
        所以一份有效的缓存本可跨更新长期复用。优先用环境变量
        ``WECHATAUTO_KEYS_DIR``，否则用 ``%LOCALAPPDATA%\\wechatauto_keys``。
        """
        dirs = []
        env = os.environ.get("WECHATAUTO_KEYS_DIR")
        if env:
            dirs.append(env)
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("USERPROFILE")
        if base:
            dirs.append(os.path.join(base, "wechatauto_keys"))
        return dirs

    def _stable_key_file(self, account: Optional[str] = None) -> Optional[str]:
        dirs = self._stable_key_dirs()
        if not dirs:
            return None
        return os.path.join(dirs[0], (account or self.account) + ".json")

    def _load_key_cache(self, path: str) -> Dict[str, bytes]:
        """读一个 keys.json（只返回格式合法的条目）。"""
        out: Dict[str, bytes] = {}
        try:
            with open(path, encoding="utf-8") as f:
                for rel, hexkey in json.load(f).items():
                    try:
                        out[rel] = bytes.fromhex(hexkey)
                    except (ValueError, TypeError):
                        pass
        except (OSError, json.JSONDecodeError):
            pass
        return out

    def _save_keys(self) -> None:
        """写密钥缓存。

        两个保护：
        1. **绝不把非空缓存覆盖成空缓存**——提取偶发失败（权限/版本/未登录）
           不该毁掉已有的好缓存，否则下次再无回退可用；
        2. 原子写入 + 保留 .bak，并同步一份到稳定目录（跨 TEMP 清理/微信更新）。
        """
        if not self._keys:
            return
        data = {k: v.hex() for k, v in self._keys.items()}
        try:
            os.makedirs(os.path.dirname(self.keys_file), exist_ok=True)
            tmp = self.keys_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            if os.path.exists(self.keys_file):
                try:
                    with open(self.keys_file, "rb") as src, \
                            open(self.keys_file + ".bak", "wb") as dst:
                        dst.write(src.read())
                except OSError:
                    pass
            os.replace(tmp, self.keys_file)
        except OSError:
            pass
        # 稳定副本
        sf = self._stable_key_file()
        if sf:
            try:
                os.makedirs(os.path.dirname(sf), exist_ok=True)
                with open(sf, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
            except OSError:
                pass

    # ------------------------------------------------------------------
    # 解密与查询
    # ------------------------------------------------------------------
    WAL_HEADER_SZ = 32   # WCDB WAL 文件头
    WAL_FRAME_SZ = 4120  # 帧头 24 字节(大端 pgno + 校验等) + 4096 加密页

    def _auto_diagnose_key_failure(self, rel: str) -> None:
        """密钥缺失报错时的自动诊断，向 stderr 输出三项最常见根因：
        1) Python 位数（32 位 Python 读不了 64 位微信进程内存）；
        2) 微信进程读取权限（管理员权限不匹配 → OpenProcess 失败 → 0 密钥）；
        3) 多账号目录与所选账号对比（选错账号 → 密钥验证不过）。
        """
        print("[wechatauto] 密钥诊断: '%s' 无可用密钥" % rel, file=sys.stderr)
        bits = 64 if sys.maxsize > 2**32 else 32
        if bits != 64:
            print("[wechatauto]  >> 当前 Python 是 %d 位，而微信 4.x 是 64 位进程。"
                  "请改用 64 位 Python（python -c \"import struct; print(struct.calcsize('P')*8)\" 应输出 64）"
                  % bits, file=sys.stderr)
        import subprocess as _sp
        try:
            r = _sp.run(
                ["tasklist", "/FI", "IMAGENAME eq Weixin.exe", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, encoding="gbk", errors="replace",
                creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            return
        pids = []
        for line in (r.stdout or "").strip().splitlines():
            parts = line.strip('"').split('","')
            if len(parts) >= 2 and parts[1].isdigit():
                pids.append(int(parts[1]))
        if not pids:
            print("[wechatauto]  >> 未检测到 Weixin.exe 进程，请先登录微信并保持窗口打开",
                  file=sys.stderr)
            return
        perms = []
        for pid in pids:
            h = _k32.OpenProcess(0x0010 | 0x0400, False, pid)
            if not h:
                err = ctypes.get_last_error()
                perms.append((pid, False, err))
            else:
                _k32.CloseHandle(h)
                perms.append((pid, True, 0))
        blocked = [p for p, ok, err in perms if not ok]
        if blocked:
            print("[wechatauto]  >> 部分微信进程无法读取内存 (PID %s，错误码 %s)："
                  "请用管理员身份运行 Python（若微信本身以管理员运行），"
                  "或取消微信的\"以管理员身份运行\"后重新登录"
                  % (", ".join(str(p) for p, _, _ in blocked),
                     ", ".join(str(e) for _, _, e in blocked)),
                  file=sys.stderr)
        accounts = [
            os.path.basename(d)
            for d in _find_account_dirs(self.db_dir)
        ]
        if len(accounts) > 1:
            print("[wechatauto]  >> 检测到多个微信账号目录: %s；当前自动选择: %s。"
                  "若报错，请用 WeChatDB(account=\"当前登录账号\") 显式指定"
                  % (", ".join(sorted(accounts)), self.account),
                  file=sys.stderr)
        print("[wechatauto] 密钥诊断完成，以上为自动检测结果。完整排查请运行 "
              "python -m wechatauto.diagnose_keys", file=sys.stderr)

    def _open(self, rel: str) -> sqlite3.Connection:
        """打开解密(并合并 -wal 增量)后的只读库。

        解密结果缓存到 workdir；主库或 WAL 有变化时：
        - 主库被 checkpoint 改写（mtime/size 变化）或 WAL 被重置 → 全量重建；
        - 仅 WAL 追加了新帧 → 增量合并新帧（秒级）。
        """
        if rel not in self._keys:
            self._auto_diagnose_key_failure(rel)
            raise RuntimeError(
                "数据库无可用密钥: %s。请确认微信已登录且保持窗口打开。"
                "常见原因：① 32 位 Python 读不了 64 位微信内存；"
                "② 本脚本权限低于微信（微信以管理员运行时，脚本也要以管理员运行）；"
                "③ 多账号机器选错账号（用 WeChatDB(account=\"当前登录账号\") 指定）。"
                "仍复现请运行 python -m wechatauto.diagnose_keys 并把完整输出发给维护者。"
                "也可删除密钥缓存强制重新提取后重试: %s"
                % (rel, self.keys_file)
            )
        src = self._db_path(rel)
        dst = os.path.join(self.workdir, rel.replace(os.sep, "__"))
        key = self._keys[rel]
        src_mtime = os.path.getmtime(src)
        src_size = os.path.getsize(src)
        wal_path = self._wal_path(rel)
        wal_mtime = 0.0
        wal_size = 0
        wal_salt = ""
        if wal_path:
            try:
                wal_stat = os.stat(wal_path)
                wal_mtime = wal_stat.st_mtime
                wal_size = wal_stat.st_size
                with open(wal_path, "rb") as wal_handle:
                    wal_salt = wal_handle.read(24)[16:24].hex()
            except OSError:
                # 微信 checkpoint 可能在检查间隙删除 WAL，回退为无 WAL 状态。
                wal_path = None
                wal_mtime = 0.0
                wal_size = 0
                wal_salt = ""
        stamp = dst + ".stamp"
        old = None
        if os.path.exists(stamp):
            try:
                with open(stamp, "r") as f:
                    parts = f.read().split(",")
                old = {
                    "ver": int(parts[0]),
                    "mtime": float(parts[1]),
                    "size": int(parts[2]),
                    "wal_mtime": float(parts[3]),
                    "wal_size": int(parts[4]),
                    "applied": int(parts[5]),
                    "wal_salt": parts[6],
                }
                if old["ver"] != STAMP_VERSION:
                    old = None
            except (ValueError, OSError, IndexError):
                old = None
        build = (not old or old["mtime"] != src_mtime or old["size"] != src_size
                 or old["wal_mtime"] != wal_mtime or old["wal_size"] != wal_size
                 or old["wal_salt"] != wal_salt)
        attempt = 0
        while build:
            attempt += 1
            full = (not old or old["mtime"] != src_mtime or old["size"] != src_size
                    or wal_size < old["wal_size"] or wal_size == 0
                    or old["wal_salt"] != wal_salt)
            if full:
                self._decrypt_file(src, dst, key)
                applied = 0
            else:
                applied = old["applied"]
            if wal_path and wal_size > self.WAL_HEADER_SZ:
                applied = self._merge_wal(dst, wal_path, key, applied)
            else:
                applied = 0
            if self._check_merged(dst):
                build = False
                os.makedirs(os.path.dirname(stamp), exist_ok=True)
                with open(stamp, "w") as f:
                    f.write("%d,%r,%d,%r,%d,%d,%s"
                            % (STAMP_VERSION, src_mtime, src_size, wal_mtime,
                               wal_size, applied, wal_salt))
            elif attempt >= 3:
                raise RuntimeError("数据库合并失败(文件被微信并发改写): %s" % rel)
            else:
                old = None  # 合并结果损坏 → 全量重建重试
        conn = sqlite3.connect(_sqlite_ro_uri(dst), uri=True)
        conn.row_factory = sqlite3.Row
        conn.text_factory = _sqlite_text_factory
        return conn

    @staticmethod
    def _check_merged(dst: str) -> bool:
        """校验解密/合并结果可完整读取。

        只兜底 sqlite_master 无法发现数据页损坏：WAL 若带入过期/错位页，
        schema 树可能仍正常，但表数据页已损坏，直到 SELECT 才抛
        "database disk image is malformed"。这里用 PRAGMA quick_check
        全库校验（含数据页与索引页），损坏时返回 False，触发全量重建重试。
        """
        try:
            conn = sqlite3.connect(_sqlite_ro_uri(dst), uri=True)
            try:
                # 大型消息库逐页 quick_check 会额外完整扫描数百 MB，让用户在
                # “正在读取”阶段等待数分钟。先验证 schema 可读；实际范围查询
                # 使用 strict 模式，若数据页损坏仍会清缓存并完整重建重试。
                if os.path.getsize(dst) > 16 * 1024 * 1024:
                    conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
                    rows = [("ok",)]
                else:
                    rows = conn.execute("PRAGMA quick_check(1)").fetchall()
            finally:
                conn.close()
            return bool(rows) and all(str(r[0]) == "ok" for r in rows)
        except sqlite3.Error:
            return False

    def _wal_path(self, rel: str) -> Optional[str]:
        wal = self._db_path(rel) + "-wal"
        return wal if os.path.exists(wal) else None

    def _merge_wal(
        self,
        dst: str,
        wal_path: str,
        key: bytes,
        from_frame: int,
        *,
        touched_pages: Optional[set] = None,
    ) -> int:
        """把 -wal 中的加密帧按页号覆盖进已解密的主库文件，返回已应用帧数。

        帧结构（WCDB/SQLite，全部大端）：[0:4] 页号, [4:8] 提交页数(非0表示事务提交),
        [8:16] salt, [16:24] 校验。帧内页面与主库页相同加密格式，直接用库密钥解密。
        页 1 帧用页 1 专用布局（数据区 [16:4016]，IV 在 [4016:4032]）解密。

        严格遵循 SQLite WAL 规范（关键修复 WCDB 4 MiB 预分配常驻 WAL）：
        1. 遇到首个 salt 与 WAL 头不一致（或 pgno==0）的帧即立刻停止扫描，绝不把
           ``last`` 推进到预分配尾部旧帧，否则后续新写入的帧会被永久跳过；
        2. 仅按事务原子落盘：先缓存未提交帧，遇到 ``commit_pages > 0`` 的提交帧再统一
           写入主库并推进 ``last``，避免读到半截事务导致 B-tree 损坏。
        """
        if not os.path.exists(dst):
            return 0
        for suffix in ("-wal", "-shm"):
            try:
                os.remove(dst + suffix)
            except OSError:
                pass
        Cipher, algorithms, modes = _get_cipher_mods()
        raw_key = key[:32] if len(key) == 48 else key
        aes_alg = algorithms.AES(raw_key)
        out = open(dst, "r+b")
        try:
            max_pgno = 0
            commit_db_pages = 0
            last = from_frame
            pending_tx: Dict[int, bytes] = {}
            tx_corrupt = False
            with open(wal_path, "rb") as wal:
                wal_hdr = wal.read(self.WAL_HEADER_SZ)
                if len(wal_hdr) < self.WAL_HEADER_SZ:
                    return from_frame
                wal_magic = wal_hdr[:4]
                if wal_magic not in (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83"):
                    return from_frame
                wal_page_sz = struct.unpack(">I", wal_hdr[8:12])[0]
                if wal_page_sz != PAGE_SZ:
                    return from_frame
                big_endian_cksum = wal_magic == b"\x37\x7f\x06\x83"
                cksum_pair_iter = struct.Struct(">II" if big_endian_cksum else "<II").iter_unpack
                cksum_page_unpack = struct.Struct(">1024I" if big_endian_cksum else "<1024I").unpack

                def _wal_cksum(buf, s0: int, s1: int) -> Tuple[int, int]:
                    if len(buf) == PAGE_SZ:
                        words = cksum_page_unpack(buf)
                        for idx_w in range(0, 1024, 2):
                            s0 = (s0 + words[idx_w] + s1) & 0xFFFFFFFF
                            s1 = (s1 + words[idx_w + 1] + s0) & 0xFFFFFFFF
                        return s0, s1
                    for x0, x1 in cksum_pair_iter(buf):
                        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
                        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
                    return s0, s1

                hdr_s0, hdr_s1 = _wal_cksum(wal_hdr[:24], 0, 0)
                stored_hdr_s0, stored_hdr_s1 = struct.unpack(">II", wal_hdr[24:32])
                verify_wal_cksum = (hdr_s0 == stored_hdr_s0 and hdr_s1 == stored_hdr_s1)
                ck_s0, ck_s1 = hdr_s0, hdr_s1

                wal_salt = wal_hdr[16:24]
                wal_size = os.path.getsize(wal_path)
                n = (wal_size - self.WAL_HEADER_SZ) // self.WAL_FRAME_SZ
                frame_sz = self.WAL_FRAME_SZ
                if from_frame > 0:
                    if from_frame > n:
                        return -1
                    wal.seek(self.WAL_HEADER_SZ + (from_frame - 1) * frame_sz)
                    prev_hdr = wal.read(24)
                    if len(prev_hdr) < 24 or prev_hdr[8:16] != wal_salt:
                        return -1
                    if verify_wal_cksum:
                        ck_s0, ck_s1 = struct.unpack(">II", prev_hdr[16:24])
                if from_frame < n:
                    wal.seek(self.WAL_HEADER_SZ + from_frame * frame_sz)
                batch_frames = 256  # ~1 MiB per batch: avoids multi-hundred-MB RAM spikes on large WALs
                cur_frame = from_frame
                stop_scan = False
                while cur_frame < n and not stop_scan:
                    want = min(batch_frames, n - cur_frame)
                    chunk_buf = wal.read(want * frame_sz)
                    if not chunk_buf:
                        break
                    chunk_mv = memoryview(chunk_buf)
                    available = len(chunk_buf) // frame_sz
                    for idx in range(available):
                        i = cur_frame + idx
                        base = idx * frame_sz
                        hdr = chunk_mv[base:base + 24]
                        if hdr[8:16] != wal_salt:
                            stop_scan = True
                            break
                        pgno, commit_pages = struct.unpack(">II", hdr[:8])
                        if pgno == 0:
                            stop_scan = True
                            break
                        page_mv = chunk_mv[base + 24:base + frame_sz]
                        if verify_wal_cksum:
                            ck_s0, ck_s1 = _wal_cksum(hdr[:8], ck_s0, ck_s1)
                            ck_s0, ck_s1 = _wal_cksum(page_mv, ck_s0, ck_s1)
                            exp_s0, exp_s1 = struct.unpack(">II", hdr[16:24])
                            if ck_s0 != exp_s0 or ck_s1 != exp_s1:
                                stop_scan = True
                                break
                        page = bytes(page_mv)
                        pt = _decrypt_page(key, page, pgno, aes_alg=aes_alg)
                        valid = True
                        if pgno == 1:
                            # 明文头模式（48B key）页 1 前 16 字节保留明文头，
                            # SQLite 规范 [16:18]=页大小(0x1000=4096)、[18:20]=写/读版本(1或2)。
                            if len(key) == 48:
                                if (
                                    len(pt) < PAGE_SZ
                                    or pt[16:18] != b"\x10\x00"
                                    or pt[18] not in (1, 2)
                                    or pt[19] not in (1, 2)
                                ):
                                    valid = False
                            elif pt[:16] != _SQLITE_MAGIC:
                                valid = False
                        elif not verify_wal_cksum and pt[0] not in (0, 1, 2, 3, 4, 5, 10, 13):
                            # Allow standard SQLite B-tree pages (2,5,10,13), overflow/freelist (0),
                            # and auto_vacuum pointer-map pages (1,3,4).
                            valid = False
                        if not valid:
                            tx_corrupt = True
                        elif not tx_corrupt:
                            pending_tx[pgno] = pt
                        if commit_pages > 0:
                            if tx_corrupt:
                                # Abort corrupted transaction atomically instead of partial-writing pages.
                                pending_tx.clear()
                                tx_corrupt = False
                                stop_scan = True
                                break
                            prev_pgno = -2
                            for tx_pgno in sorted(pending_tx):
                                tx_pt = pending_tx[tx_pgno]
                                if tx_pgno != prev_pgno + 1:
                                    out.seek((tx_pgno - 1) * PAGE_SZ)
                                out.write(tx_pt)
                                prev_pgno = tx_pgno
                                if touched_pages is not None:
                                    touched_pages.add(tx_pgno)
                                if tx_pgno > max_pgno:
                                    max_pgno = tx_pgno
                            pending_tx.clear()
                            commit_db_pages = max(commit_db_pages, commit_pages)
                            last = i + 1
                    cur_frame += available
            if max_pgno > 0 or commit_db_pages > 0:
                out.flush()
                db_pages = (os.path.getsize(dst) + 4095) // PAGE_SZ
                out.seek(0)
                page1 = out.read(PAGE_SZ)
                if len(page1) >= 32:
                    hdr_pages = struct.unpack(">I", page1[28:32])[0]
                    new_pages = max(hdr_pages, max_pgno, commit_db_pages, db_pages)
                    if new_pages != hdr_pages:
                        page1 = page1[:28] + struct.pack(">I", new_pages) + page1[32:]
                        out.seek(0)
                        out.write(page1)
                        if touched_pages is not None:
                            touched_pages.add(1)
                out.flush()
        finally:
            out.close()
        return last

    def _decrypt_file(
        self,
        src: str,
        dst: str,
        key: bytes,
        *,
        page_tags_out: Optional[bytearray] = None,
        workers: Optional[int] = None,
    ) -> None:
        Cipher, algorithms, modes = _get_cipher_mods()
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        chunk_pages = 512
        chunk_size = PAGE_SZ * chunk_pages
        is_48b = len(key) == 48
        raw_key = key[:32] if is_48b else key
        aes_alg = algorithms.AES(raw_key)
        collect_tags = page_tags_out is not None
        enc_end = PAGE_SZ - RESERVE_SZ  # 4016 (exact multiple of 16)

        def decrypt_chunk(first_pgno: int, data: bytes):
            data_len = len(data)
            page_count = (data_len + PAGE_SZ - 1) // PAGE_SZ
            # Pre-zeroed buffer ensures the 80-byte trailing SQLCipher reserve stays zeroed.
            out = bytearray(page_count * PAGE_SZ)
            out_mv = memoryview(out)
            mv = memoryview(data)
            tags = bytearray(page_count * 16) if collect_tags else None
            for idx in range(page_count):
                offset = idx * PAGE_SZ
                end_off = offset + PAGE_SZ
                pgno = first_pgno + idx
                if end_off <= data_len:
                    if tags is not None:
                        t_off = idx * 16
                        tags[t_off:t_off + 16] = mv[offset + PAGE_SZ - 64:offset + PAGE_SZ - 48]
                    iv = bytes(mv[offset + enc_end:offset + enc_end + 16])
                    dec = Cipher(aes_alg, modes.CBC(iv)).decryptor()
                    if pgno == 1:
                        use_plain_hdr = is_48b and bytes(mv[offset:offset + 16]) != key[32:48]
                        out_mv[offset:offset + 16] = mv[offset:offset + 16] if use_plain_hdr else _SQLITE_MAGIC
                        # 4000B ciphertext -> 4016B slice gives >= len+15 bytes required by update_into
                        dec.update_into(mv[offset + 16:offset + enc_end], out_mv[offset + 16:offset + enc_end + 16])
                    else:
                        # 4016B ciphertext -> 4032B slice gives >= len+15 bytes required by update_into
                        dec.update_into(mv[offset:offset + enc_end], out_mv[offset:offset + enc_end + 16])
                    dec.finalize()
                else:
                    page = data[offset:] + b"\x00" * (end_off - data_len)
                    if tags is not None:
                        t_off = idx * 16
                        tags[t_off:t_off + 16] = page[PAGE_SZ - 64:PAGE_SZ - 48]
                    out_mv[offset:end_off] = _decrypt_page(key, page, pgno, aes_alg=aes_alg)
            out_mv.release()
            mv.release()
            return out, tags

        try:
            src_size = os.path.getsize(src)
        except OSError:
            src_size = 0
        tmp_dst = f"{dst}.decrypt.{os.getpid()}.{threading.get_ident()}.tmp"
        if page_tags_out is not None:
            page_tags_out.clear()
        if workers is None:
            tls_cap = getattr(getattr(self, "_tls", None), "decrypt_workers", None)
            if isinstance(tls_cap, int) and tls_cap >= 1:
                workers = tls_cap
        try:
            if src_size <= _SMALL_DECRYPT_THRESHOLD or (workers is not None and workers <= 1):
                with open(src, "rb") as fin, open(tmp_dst, "wb") as fout:
                    pgno = 1
                    while True:
                        data = fin.read(chunk_size)
                        if not data:
                            break
                        out_buf, tag_buf = decrypt_chunk(pgno, data)
                        fout.write(out_buf)
                        if page_tags_out is not None and tag_buf is not None:
                            page_tags_out.extend(tag_buf)
                        pgno += (len(data) + PAGE_SZ - 1) // PAGE_SZ
            else:
                pool_workers = min(8, max(2, workers if workers is not None else (os.cpu_count() or 2)))
                pending = deque()
                with open(src, "rb") as fin, open(tmp_dst, "wb") as fout, \
                        ThreadPoolExecutor(max_workers=pool_workers, thread_name_prefix="wxdb-decrypt") as pool:
                    pgno = 1
                    while True:
                        data = fin.read(chunk_size)
                        if not data:
                            break
                        pending.append(pool.submit(decrypt_chunk, pgno, data))
                        pgno += (len(data) + PAGE_SZ - 1) // PAGE_SZ
                        if len(pending) >= pool_workers * 2:
                            out_buf, tag_buf = pending.popleft().result()
                            fout.write(out_buf)
                            if page_tags_out is not None and tag_buf is not None:
                                page_tags_out.extend(tag_buf)
                    while pending:
                        out_buf, tag_buf = pending.popleft().result()
                        fout.write(out_buf)
                        if page_tags_out is not None and tag_buf is not None:
                            page_tags_out.extend(tag_buf)
            for suffix in ("-wal", "-shm"):
                try:
                    os.remove(dst + suffix)
                except OSError:
                    pass
            for rep_attempt in range(4):
                try:
                    os.replace(tmp_dst, dst)
                    break
                except PermissionError:
                    if rep_attempt >= 3:
                        raise
                    time.sleep(0.025 * (2 ** rep_attempt))
        except Exception:
            if page_tags_out is not None:
                page_tags_out.clear()
            try:
                os.remove(tmp_dst)
            except OSError:
                pass
            raise

    def _sync_decrypted_file(
        self,
        src: str,
        dst: str,
        key: bytes,
        old_tags: bytearray,
        dirty_pages: Optional[set] = None,
    ) -> Tuple[bytearray, int]:
        """按页比对加密 HMAC 指纹，仅增量重解 checkpoint 变更页与 WAL 脏页。

        大型消息分片（数百 MB 至数 GB）每次 checkpoint 实际只改写少量页面，
        增量同步可直接跳过 99%+ 未变页的 AES-CBC 解密与全盘临时文件重写。
        """
        src_size = os.path.getsize(src)
        new_total_pages = (src_size + PAGE_SZ - 1) // PAGE_SZ
        if new_total_pages <= 0:
            raise OSError("source database is empty")
        old_total_pages = len(old_tags) // 16
        if old_total_pages <= 0 or os.path.getsize(dst) < old_total_pages * PAGE_SZ:
            raise OSError("cached decrypted copy incompatible with page tags")
        tags = bytearray(old_tags)
        if new_total_pages > old_total_pages:
            tags.extend(b"\x00" * ((new_total_pages - old_total_pages) * 16))
        elif new_total_pages < old_total_pages:
            del tags[new_total_pages * 16:]
        old_mv = memoryview(old_tags)
        dirty = dirty_pages or set()
        _Cipher, algorithms, _modes = _get_cipher_mods()
        raw_key = key[:32] if len(key) == 48 else key
        aes_alg = algorithms.AES(raw_key)
        chunk_pages = 512
        chunk_size = PAGE_SZ * chunk_pages
        updated = 0
        for suffix in ("-wal", "-shm"):
            try:
                os.remove(dst + suffix)
            except OSError:
                pass
        with open(src, "rb") as fin, open(dst, "r+b") as fout:
            pgno = 1
            last_written_pgno = -2
            while True:
                data = fin.read(chunk_size)
                if not data:
                    break
                data_len = len(data)
                page_count = (data_len + PAGE_SZ - 1) // PAGE_SZ
                mv = memoryview(data)
                for idx in range(page_count):
                    cur_pgno = pgno + idx
                    offset = idx * PAGE_SZ
                    end_off = offset + PAGE_SZ
                    tag_off = (cur_pgno - 1) * 16
                    if end_off <= data_len:
                        tag_mv = mv[offset + PAGE_SZ - 64:offset + PAGE_SZ - 48]
                        if (
                            cur_pgno > old_total_pages
                            or cur_pgno in dirty
                            or tag_mv != old_mv[tag_off:tag_off + 16]
                        ):
                            plain = _decrypt_page(
                                key, data[offset:end_off], cur_pgno, aes_alg=aes_alg,
                            )
                            if cur_pgno != last_written_pgno + 1:
                                fout.seek((cur_pgno - 1) * PAGE_SZ)
                            fout.write(plain)
                            last_written_pgno = cur_pgno
                            if tag_off + 16 > len(tags):
                                tags.extend(b"\x00" * (tag_off + 16 - len(tags)))
                            tags[tag_off:tag_off + 16] = tag_mv
                            updated += 1
                    else:
                        page = data[offset:] + b"\x00" * (end_off - data_len)
                        tag_bytes = page[PAGE_SZ - 64:PAGE_SZ - 48]
                        if (
                            cur_pgno > old_total_pages
                            or cur_pgno in dirty
                            or tag_bytes != old_mv[tag_off:tag_off + 16]
                        ):
                            plain = _decrypt_page(
                                key, page, cur_pgno, aes_alg=aes_alg,
                            )
                            if cur_pgno != last_written_pgno + 1:
                                fout.seek((cur_pgno - 1) * PAGE_SZ)
                            fout.write(plain)
                            last_written_pgno = cur_pgno
                            if tag_off + 16 > len(tags):
                                tags.extend(b"\x00" * (tag_off + 16 - len(tags)))
                            tags[tag_off:tag_off + 16] = tag_bytes
                            updated += 1
                pgno += page_count
            actual_pages = max(0, pgno - 1)
            if actual_pages * 16 < len(tags):
                del tags[actual_pages * 16:]
            elif actual_pages * 16 > len(tags):
                tags.extend(b"\x00" * (actual_pages * 16 - len(tags)))
            expected_size = actual_pages * PAGE_SZ
            fout.seek(0, os.SEEK_END)
            if fout.tell() != expected_size:
                fout.truncate(expected_size)
            fout.flush()
        return tags, updated

    def _message_dbs(self) -> List[str]:
        """返回当前所有消息分片库。微信运行中可能新建分片（如 message_5.db），
        因此每次动态重扫磁盘并补齐新库密钥，而不是用 __init__ 时的静态缓存。
        """
        self._refresh_db_files()
        return sorted(
            rel for rel, _path, _ in self._db_files
            if _MSG_DB_RE.match(rel.replace(os.sep, "/"))
        )

    def _refresh_db_files(self) -> None:
        """重扫磁盘上的 db 文件；发现新文件时补提取其密钥，避免旧缓存漏掉新分片。

        性能：仅当 message 目录下的文件清单有变化（新增 message_5.db 等）或首次
        调用时才做全量重扫，否则直接复用 __init__ 时的扫描结果。
        """
        msg_dir = os.path.join(self.account_dir, "db_storage", "message")
        try:
            cur = sorted(
                n for n in os.listdir(msg_dir)
                if n.casefold().endswith(".db")
                and not n.casefold().endswith("-wal")
                and not n.casefold().endswith("-shm")
            )
        except OSError:
            return
        prev = sorted(
            os.path.basename(path)
            for rel, path, _ in self._db_files
            if _ANY_MSG_DB_RE.match(rel.replace(os.sep, "/"))
        )
        missing_required_msg = any(
            _MSG_DB_RE.match(rel.replace(os.sep, "/")) and rel not in self._keys
            for rel, _, _ in self._db_files
        )
        now_mono = time.monotonic()
        last_retry_at = float(getattr(self, "_last_key_retry_at", 0.0) or 0.0)
        last_scanned = getattr(self, "_last_scanned_msg_files", None)
        if cur == prev:
            if not missing_required_msg or (now_mono - last_retry_at) < 5.0:
                return
        elif last_scanned == cur and (now_mono - last_retry_at) < 5.0:
            # Avoid hammering ReadProcessMemory every 2s poll while an unmaterialized/unkeyed shard stays unchanged.
            return
        refresh_lock = getattr(self, "_refresh_files_lock", None)
        if refresh_lock is None:
            refresh_lock = threading.Lock()
            self._refresh_files_lock = refresh_lock
        with refresh_lock:
            now_locked = time.monotonic()
            if (
                cur != prev
                and getattr(self, "_last_scanned_msg_files", None) == cur
                and (now_locked - float(getattr(self, "_last_key_retry_at", 0.0) or 0.0)) < 5.0
            ):
                return
            current = self._collect_db_files()
            files_changed = current != self._db_files
            req_fn = getattr(self, "_required_key_rels", None)
            allowed_rels = set(req_fn()) if callable(req_fn) else None
            # Recompute allowed_rels against `current` so brand-new rollover shards are included.
            if allowed_rels is not None:
                for rel, path, _ in current:
                    if _MSG_DB_RE.match(rel.replace(os.sep, "/")):
                        allowed_rels.add(rel)
            if not files_changed and not missing_required_msg:
                self._last_scanned_msg_files = list(cur)
                return
            self._last_key_retry_at = time.monotonic()
            self._last_scanned_msg_files = list(cur)
            # Probe keys for newly discovered shards before publishing them into self._db_files.
            prev_files = self._db_files
            if files_changed:
                self._db_files = current
            new_rels = [
                rel for rel, path, _ in current
                if (allowed_rels is None or rel in allowed_rels)
                and (rel not in self._keys or not self._key_works(rel))
            ]
            if new_rels:
                try:
                    extracted = self.extract_keys(required_rels=new_rels)
                    self._keys.update(extracted)
                    self._save_keys()
                except Exception:
                    pass
            # Only expose newly rolled-over message shards once their key is verified,
            # preventing concurrent readers from crashing on unmaterialized 0-byte shards.
            prev_rel_set = {rel for rel, _, _ in prev_files}
            if files_changed:
                published = [
                    item for item in current
                    if item[0] in prev_rel_set
                    or not _MSG_DB_RE.match(item[0].replace(os.sep, "/"))
                    or item[0] in self._keys
                ]
                self._db_files = published
            self.unkeyed = [
                rel for rel, _, _ in self._db_files if not self._key_works(rel)
            ]

    def _find_msg_table(self, user: str, conns: List[sqlite3.Connection]) -> Optional[Tuple[sqlite3.Connection, str]]:
        """定位会话消息表（只返回第一个命中分片，兼容旧接口；跨分片请用 _find_msg_tables）"""
        target = "Msg_" + _md5_hex(user.encode())
        for conn in conns:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (target,),
            ).fetchone()
            if row:
                return conn, target
        return None

    def _find_msg_tables(self, user: str, conns: List[sqlite3.Connection]) -> List[Tuple[sqlite3.Connection, str]]:
        """定位会话消息表的全部命中分片（同一 Msg_ 表可能拆分在 message_0..N）。"""
        target = "Msg_" + _md5_hex(user.encode())
        found = []
        for conn in conns:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (target,),
            ).fetchone()
            if row:
                found.append((conn, target))
        return found

    def _invalidate_cache(self) -> None:
        """删除 workdir 中全部解密缓存(.db/.stamp)，key 缓存除外。

        下一次 _open 会对每份库全量解密重建。media 图片等副产物不受影响。
        """
        self._sender_id_cache = None
        group_cache = getattr(self, "_group_sender_id_cache", None)
        if isinstance(group_cache, dict):
            cache_lock = getattr(self, "_group_sender_cache_lock", None)
            if cache_lock is not None:
                with cache_lock:
                    group_cache.clear()
            else:
                group_cache.clear()
        try:
            names = os.listdir(self.workdir)
        except OSError:
            return
        removed = 0
        for n in names:
            if n.endswith(".db") or n.endswith(".stamp"):
                try:
                    os.remove(os.path.join(self.workdir, n))
                    removed += 1
                except OSError:
                    pass
        if removed:
            sys.stderr.write("[wechatauto] 已清 %d 个缓存文件等待重建\n" % removed)

    def _msg_conns(self, user: str, _retry: bool = True) -> List[Tuple[sqlite3.Connection, str]]:
        """打开消息库并定位用户消息表（调用方负责 close 连接）。

        返回该会话**全部分片**的 (conn, table)。同一 Msg_<md5> 表可能分布在
        多个 message_N.db 分片（按时间/容量横向切分），必须全部读齐才能
        拿到完整消息序列。
        """
        conns = []
        try:
            for rel in self._message_dbs():
                conns.append(self._open(rel))
            found = self._find_msg_tables(user, conns)
        except sqlite3.DatabaseError as exc:
            for c in conns:
                c.close()
            if _retry and _is_malformed(exc):
                sys.stderr.write("[wechatauto] 消息库损坏(%s)，清缓存重建并重试\n" % exc)
                self._invalidate_cache()
                return self._msg_conns(user, _retry=False)
            raise
        except Exception:
            for c in conns:
                c.close()
            raise
        if not found:
            for c in conns:
                c.close()
            return []
        # 只保留命中的连接，其余分片库立即关闭，避免 Windows 下删除缓存被占用
        keep = {id(c) for c, _ in found}
        for c in conns:
            if id(c) not in keep:
                c.close()
        return found

    def _msg_conn(self, user: str, _retry: bool = True) -> Optional[Tuple[sqlite3.Connection, str]]:
        """兼容旧接口：只返回第一个命中分片（跨分片场景请用 _msg_conns）。"""
        found = self._msg_conns(user, _retry=_retry)
        return found[0] if found else None

    def _run_msg_query(self, user: str, build):
        """对消息库执行只读查询；查询到库损坏时清缓存重建并重试一次。

        build(tables) -> rows，其中 tables 为 List[(conn, table)]，覆盖该
        会话的全部命中分片（跨分片由调用方合并排序）。
        _msg_conn 已处理 schema 损坏重建，本方法兜底数据页损坏。
        重试后仍失败则抛原始异常（Listener 捕获后跳过本轮，不阻断运行）。
        找不到该会话返回 None。
        """
        for attempt in (0, 1):
            found = self._msg_conns(user)
            if not found:
                return None
            try:
                return build(found)
            except sqlite3.DatabaseError as exc:
                if attempt or not _is_malformed(exc):
                    raise
                # Close all connections BEFORE _invalidate_cache() so EphemeralWeChatDB's
                # _ShardRWLock read lock is released before acquiring write lock (no self-deadlock).
                closed = set()
                for conn, _ in found:
                    if id(conn) not in closed:
                        closed.add(id(conn))
                        try:
                            conn.close()
                        except Exception:
                            pass
                found = []
                sys.stderr.write(
                    "[wechatauto] 查询到库损坏(%s)，清缓存重建并重试\n" % exc
                )
                self._invalidate_cache()
            finally:
                closed = set()
                for conn, _ in found:
                    if id(conn) not in closed:
                        closed.add(id(conn))
                        try:
                            conn.close()
                        except Exception:
                            pass
        return None

    def _find_msg_tables_batch(
        self, users: List[str], conns: List[sqlite3.Connection],
    ) -> Dict[str, List[Tuple[sqlite3.Connection, str]]]:
        """Locate message tables for many chats with one sqlite_master query per shard."""
        table_to_users: Dict[str, List[str]] = {}
        for user in users:
            target = "Msg_" + _md5_hex(user.encode())
            table_to_users.setdefault(target, []).append(user)
        found: Dict[str, List[Tuple[sqlite3.Connection, str]]] = {user: [] for user in users}
        targets = list(table_to_users.keys())
        if not targets:
            return found
        for conn in conns:
            for start in range(0, len(targets), 500):
                chunk = targets[start:start + 500]
                placeholders = ",".join("?" * len(chunk))
                rows = conn.execute(
                    f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for row in rows:
                    tname = row[0]
                    for user in table_to_users.get(tname, ()):
                        found[user].append((conn, tname))
        return found

    def _run_multi_msg_query(self, users, build):
        """Open message shards once and query several chats from one snapshot."""
        user_list = list(dict.fromkeys(str(user) for user in users if user))
        if not user_list:
            return {}
        for attempt in (0, 1):
            conns = []
            try:
                for rel in self._message_dbs():
                    conns.append(self._open(rel))
                tables_by_user = self._find_msg_tables_batch(user_list, conns)
                return build(tables_by_user)
            except sqlite3.DatabaseError as exc:
                if attempt or not _is_malformed(exc):
                    raise
                for conn in conns:
                    try:
                        conn.close()
                    except Exception:
                        pass
                conns.clear()
                sys.stderr.write(
                    "[wechatauto] 批量查询到库损坏(%s)，清缓存重建并重试\n" % exc
                )
                self._invalidate_cache()
            finally:
                for conn in conns:
                    try:
                        conn.close()
                    except Exception:
                        pass
        return {}

    # 跨分片统一排序键：分片间 local_id 会重复（每片从 1 起），
    # 必须在分片内固定 tie-break，否则同一 sort_seq 的先后会随扫描顺序漂移。
    # 方向选 local_id ASC：实测真实库中 main 的裸扫描在重复 sort_seq 组内
    # 一律是 local_id 升序（≈rowid 顺序），因此该方向能与旧输出逐条一致
    # （local_id DESC 会反转这些重复组内的先后）。
    _MSG_ORDER_DESC = "ORDER BY sort_seq DESC, local_id ASC"
    _MSG_ORDER_ASC = "ORDER BY sort_seq ASC, local_id ASC"

    def _shard_rows(
        self, tables, sql_ext, params=(), order_ext="", per_shard_limit=None,
        strict=False, include_media_cols=True,
    ):
        """跨分片执行统一 SELECT，返回合并后的 sqlite3.Row 列表（调用方后续排序）。

        tables: _run_msg_query 传入的 [(conn, table), ...]。
        分片间 local_id 会重复（每片从 1 起），因此跨分片排序键必须带上
        local_id，不能用跨分片 LIMIT/OFFSET 直查。

        order_ext: 分片内 ORDER BY 子句（如 _MSG_ORDER_DESC）。
        per_shard_limit: 分片内 LIMIT，必须与 order_ext 使用同一排序键。
            全局前 K 行必然各自落在所属分片按同一排序键的前 K 行内（连同
            分片顺序，合并后构成 (sort_seq, 分片序, local_id) 全序），
            因此"先各片取前 K 再合并排序分页"与"全量取回再排序分页"逐条
            等价，但超大群不必再把每个分片的全部行取回 Python 排序。
            为 None 时保持原全量行为。
        """
        limit_sql = ""
        if per_shard_limit is not None:
            limit_sql = " LIMIT %d" % max(0, int(per_shard_limit))
        rows = []
        for conn, table in tables:
            try:
                columns = self._table_columns(conn, table)
                projection = self._message_projection(
                    conn, table, columns=columns, include_media_cols=include_media_cols,
                )
                table_sql_ext = self._message_sql_fragment(conn, table, sql_ext, columns=columns)
                table_order_ext = self._message_sql_fragment(conn, table, order_ext, columns=columns)
                rows += conn.execute(
                    "SELECT %s FROM %s %s %s%s" % (
                        projection, table, table_sql_ext, table_order_ext, limit_sql),
                    params,
                ).fetchall()
            except sqlite3.DatabaseError:
                if strict:
                    raise
                continue
        return rows

    def get_messages(self, user: str, limit: int = 20, offset: int = 0) -> List[dict]:
        """读取指定会话（微信号/群号）的最近消息（跨分片合并后按 sort_seq 降序）

        优化：分片内先 ORDER BY+LIMIT(limit+offset) 再合并排序取窗口。
        全局第 offset..offset+limit 行必然落在各分片同一排序键的前
        limit+offset 行内，因此结果与"全量取回再排序分页"逐条一致，
        但超大群（数万条）不再把每个分片的全部行取回 Python。
        合并排序保持与旧实现相同的稳定语义：重复 sort_seq 时先分片顺序、
        再分片内 local_id 升序（已在分片内 ORDER BY 固定）。
        """
        cap = max(0, int(limit)) + max(0, int(offset))
        rows = self._run_msg_query(
            user,
            lambda tables: self._shard_rows(
                tables, "", order_ext=self._MSG_ORDER_DESC, per_shard_limit=cap,
                include_media_cols=False,
            ),
        )
        if not rows:
            return []
        rows.sort(key=lambda r: r["sort_seq"], reverse=True)
        return self._msg_rows_to_dicts(rows[offset:offset + limit], user)

    def get_messages_in_range(
        self, user: str, start_ts: int, end_ts: int,
        text_only: bool = False, max_rows: int = 250_001,
    ) -> List[dict]:
        """按时间范围一次读取会话消息，避免从最新消息反向分页扫描完整历史。

        范围查询对每个命中分片直接使用 ``create_time`` 过滤，并让数据库错误
        进入 ``_run_msg_query`` 的缓存重建重试流程，不能再静默返回空列表。
        ``max_rows`` 会多取至多一条，方便调用方准确识别超限。
        """
        start_ts, end_ts = int(start_ts), int(end_ts)
        if end_ts < start_ts:
            raise ValueError("end_ts must be greater than or equal to start_ts")
        cap = max(1, int(max_rows))
        # 微信 4.x 的 sort_seq 以毫秒表示时间，并有单列索引；create_time 没有
        # 索引。先用 ±5 分钟宽容窗口的 sort_seq 缩窄索引扫描范围，再用精确
        # create_time 过滤，既保持索引极速又避免本地时钟偏差或离线同步丢边界消息。
        where = (
            "WHERE sort_seq >= ? AND sort_seq <= ? "
            "AND create_time >= ? AND create_time <= ?"
        )
        params = [max(0, start_ts * 1000 - 300_000), end_ts * 1000 + 300_999, start_ts, end_ts]
        if text_only:
            # 微信 4.x 还会把真实类型编码在复合整数的低 32 位/低字节中；
            # 同时包含 1（纯文本）与 49（引用回复 / 链接 / 群文件 / 合并转发 / 群公告 / 视频号 / 群接龙），
            # 对复合 49 消息在 SQL 层按高 32 位子类型预筛，跳过红包/转账等无效 XML 卡片。
            where += (
                " AND (local_type IN (1, 49) OR (local_type > 65535 AND ("
                "(local_type & 4294967295) = 1 OR (local_type & 255) = 1 OR ("
                "((local_type & 4294967295) = 49 OR (local_type & 255) = 49) AND ("
                "local_type <= 4294967295 OR (local_type >> 32) IN (0,1,4,5,6,19,24,33,36,51,53,57,63,74,87)"
                ")))))"
            )
        def range_rows(tables):
            collected: List[dict] = []
            batch_sz = 4096
            for shard_idx, (conn, table) in enumerate(tables):
                columns = self._table_columns(conn, table)
                projection = self._message_projection(
                    conn, table, columns=columns, include_media_cols=False,
                )
                table_where = self._message_sql_fragment(conn, table, where, columns=columns)
                expected_index = table + "_SORTSEQ"
                index_names = {
                    str(item[1]).casefold(): str(item[1]) for item in conn.execute(
                        "PRAGMA index_list(%s)" % self._quote_identifier(table)
                    ).fetchall()
                }
                actual_index = index_names.get(expected_index.casefold())
                if actual_index:
                    idx_ident = (
                        actual_index
                        if actual_index.replace("_", "").isalnum()
                        else self._quote_identifier(actual_index)
                    )
                    index_sql = " INDEXED BY %s" % idx_ident
                else:
                    index_sql = ""
                shard_key = f"{id(conn)}:{table}"
                cur = conn.execute(
                    "SELECT %s FROM %s%s %s ORDER BY sort_seq ASC, local_id ASC" % (
                        projection, table, index_sql, table_where,
                    ),
                    tuple(params),
                )
                shard_accepted = 0
                try:
                    while shard_accepted < cap:
                        batch = cur.fetchmany(batch_sz)
                        if not batch:
                            break
                        converted_batch = self._msg_rows_to_dicts(batch, user, shard_key=shard_key)
                        del batch
                        if text_only:
                            converted_batch = [
                                item for item in converted_batch
                                if item.get("type") in _TEXT_RICH_MSG_TYPES
                            ]
                        if not converted_batch:
                            continue
                        remaining = cap - shard_accepted
                        if len(converted_batch) > remaining:
                            converted_batch = converted_batch[:remaining]
                        collected.extend(converted_batch)
                        shard_accepted += len(converted_batch)
                finally:
                    cur.close()
                    cache_lock = getattr(self, "_group_sender_cache_lock", None)
                    all_caches = getattr(self, "_group_sender_id_cache", None)
                    if cache_lock is not None and isinstance(all_caches, dict):
                        with cache_lock:
                            all_caches.pop((shard_key, str(user)), None)
            return collected

        converted = self._run_msg_query(user, range_rows)
        if not converted:
            return []
        converted.sort(key=lambda item: (item["create_time"], item["sort_seq"], item["local_id"]))
        if len(converted) > cap:
            converted = converted[:cap]
        return converted

    def get_message_rows_for_media(self, user: str, local_id: int) -> List[dict]:
        """返回跨分片 local_id 命中的全部消息行（供媒体分发判定类型）。

        跨分片下 local_id 非全局唯一，同一 local_id 可能对应不同类型消息
        （图片/语音/文本等）。媒体下载分发时需要拿到所有候选再按类型路由。
        """
        row = self._run_msg_query(
            user,
            lambda tables: self._shard_rows(
                tables, "WHERE local_id=?",
                (local_id,),
            ),
        )
        if not row:
            return []
        row.sort(key=lambda r: r["sort_seq"], reverse=True)
        out = []
        for r in row:
            out.append({
                "local_id": r["local_id"],
                "local_type": r["local_type"],
                "server_id": r["server_id"],
                "sender_id": r["real_sender_id"],
                "create_time": r["create_time"],
                "content": r["message_content"],
                "source": r["source"],
                "packed_info": r["packed_info_data"],
                "compress_content": r["compress_content"],
                "sort_seq": r["sort_seq"],
            })
        return out

    def get_message_row(self, user: str, local_id: int,
                        local_type: Optional[int] = None) -> Optional[dict]:
        """按 local_id 读取一条消息的完整原始字段（媒体下载用，含 server_id/packed_info）。

        Args:
            local_id: 消息行号。注意跨分片下 local_id 非全局唯一，
                同一 local_id 可在不同分片对应不同类型消息。
            local_type: 可选，调用方已知消息类型时传入以精确过滤，
                避免命中其它分片中的同号异类型消息。
        """
        sql = "WHERE local_id=?"
        params = [local_id]
        if local_type is not None:
            sql += " AND local_type=?"
            params.append(local_type)
        row = self._run_msg_query(
            user,
            lambda tables: self._shard_rows(
                tables, sql, tuple(params),
            ),
        )
        if not row:
            return None
        # 跨分片下 local_id 可能重复（各分片独立计数），取 sort_seq 最新者
        row.sort(key=lambda r: r["sort_seq"], reverse=True)
        row = row[0]
        sender_id = row["real_sender_id"]
        sender_username = ""
        if sender_id and sender_id != 2:
            sender_index = self._sender_id_index()
            sender_username = sender_index.get(int(sender_id), "")
            # real_sender_id 是 message_resource 的内部数字 rowid，不是微信号。
            # 映射缺失时不能拿数字逐条查询 contact.db（既查不到又会重复开库）。
        return {
            "local_id": row["local_id"],
            "local_type": row["local_type"],
            "server_id": row["server_id"],
            "sender_id": sender_id,
            "sender_username": sender_username,
            "create_time": row["create_time"],
            "content": row["message_content"],
            "source": row["source"],
            "packed_info": row["packed_info_data"],
            "compress_content": row["compress_content"],
            "sort_seq": row["sort_seq"],
        }

    def _find_media_rows(self, user: str, types: set) -> List[int]:
        """按 local_type 直接查该会话全部媒体 local_id（降序），不受总消息分页限制。

        供批量下载场景使用（如一次性拉取某群全部图片）。
        """
        placeholders = ",".join("?" * len(types))
        rows = self._run_msg_query(
            user,
            lambda tables: self._shard_rows(
                tables,
                "WHERE local_type IN (%s)" % placeholders,
                tuple(sorted(types)),
            ),
        )
        if not rows:
            return []
        rows.sort(key=lambda r: r["sort_seq"], reverse=True)
        return [r["local_id"] for r in rows]

    def get_new_messages(
        self, user: str, since_seq: int = 0, limit: int = 200, offset: int = 0,
    ) -> List[dict]:
        """返回 sort_seq > since_seq 的新消息（升序），供轮询监听使用

        offset 用于一次轮询内继续排空超过 limit 的消息，避免高峰期只读取
        第一页后便推进水位而永久漏掉后续消息。分片内先 ORDER BY+LIMIT
        再合并取目标窗口。排序键同
        get_messages：分片内 local_id 升序固定 tie-break，跨分片保持
        稳定合并（先分片顺序），与旧实现逐条一致。
        """
        want = max(0, int(limit))
        skip = max(0, int(offset))
        cap = want + skip
        rows = self._run_msg_query(
            user,
            lambda tables: self._shard_rows(
                tables, "WHERE sort_seq > ?",
                (since_seq,),
                order_ext=self._MSG_ORDER_ASC, per_shard_limit=cap,
                strict=True, include_media_cols=False,
            ),
        )
        if not rows:
            return []
        rows.sort(key=lambda r: r["sort_seq"])
        return self._msg_rows_to_dicts(rows[skip:cap], user)

    def get_new_messages_batch(self, cursors: Dict[str, int]) -> Dict[str, List[dict]]:
        """Read several chats while opening and validating message shards once."""
        clean = {
            str(user): max(0, int(since_seq))
            for user, since_seq in dict(cursors or {}).items()
            if user
        }
        if not clean:
            return {}

        def query(tables_by_user):
            result = {}
            for user, since_seq in clean.items():
                tables = tables_by_user.get(user, [])
                rows = self._shard_rows(
                    tables, "WHERE sort_seq > ?", (since_seq,),
                    order_ext=self._MSG_ORDER_ASC, strict=True,
                    include_media_cols=False,
                ) if tables else []
                rows.sort(key=lambda row: (row["sort_seq"], row["local_id"]))
                result[user] = self._msg_rows_to_dicts(rows, user)
            return result

        return self._run_multi_msg_query(clean, query) or {
            user: [] for user in clean
        }

    def _msg_rows_to_dicts(self, rows, user: str = "", *, shard_key: str = "") -> List[dict]:
        """Convert rows and learn a sender map scoped to one group (and shard when known).

        A small number of live WeChat snapshots can omit the embedded sender
        prefix from individual rows. A numeric sender id is only reused after
        another row in the *same group/shard* has authoritatively linked it to a
        username. Conflicting links are deliberately left unresolved.
        """
        is_group = str(user or "").endswith("@chatroom")
        converted = [self._msg_row_to_dict(row, user, is_group=is_group) for row in rows]
        if not is_group:
            return converted

        cache_lock = getattr(self, "_group_sender_cache_lock", None)
        if cache_lock is None:
            cache_lock = threading.Lock()
            self._group_sender_cache_lock = cache_lock
        cache_key = (shard_key, str(user)) if shard_key else str(user)
        with cache_lock:
            all_caches = getattr(self, "_group_sender_id_cache", None)
            if all_caches is None:
                all_caches = {}
                self._group_sender_id_cache = all_caches
            if cache_key not in all_caches and len(all_caches) >= 128:
                try:
                    all_caches.pop(next(iter(all_caches)), None)
                except StopIteration:
                    pass
            sender_cache = all_caches.setdefault(cache_key, {})

            for item in converted:
                if item.get("is_self") or not item.get("sender_username"):
                    continue
                sender_id = str(item.get("sender_id") or "")
                username = str(item["sender_username"])
                if not sender_id:
                    continue
                existing = sender_cache.get(sender_id)
                if existing is None and sender_id in sender_cache:
                    continue
                if existing and existing != username:
                    sender_cache[sender_id] = None
                else:
                    sender_cache[sender_id] = username

            for item in converted:
                if item.get("is_self") or item.get("sender_username"):
                    continue
                learned = sender_cache.get(str(item.get("sender_id") or ""))
                if learned:
                    item["sender_username"] = learned
        return converted

    @staticmethod
    def _split_group_sender_prefix(content: str) -> Tuple[str, str]:
        """Split ``username:\nbody`` used by incoming WeChat 4.x group text.

        ``real_sender_id`` is not a stable rowid into SenderName2Id on current
        WeChat 4.x builds. The username embedded by WeChat in group message
        content is the authoritative sender identity.
        """
        if not isinstance(content, str):
            return "", content
        match = _GROUP_SENDER_PREFIX_RE.match(content)
        if not match:
            return "", content
        candidate = match.group(1)
        if candidate.lower() in _NON_SENDER_PREFIX_WORDS or _DATE_LIKE_PREFIX_RE.match(candidate):
            return "", content
        return candidate, content[match.end():]

    def _msg_row_to_dict(self, r, user: str = "", *, is_group: Optional[bool] = None) -> dict:
        content = r["message_content"]
        mtype = WeChatDB._msg_type_name(r["local_type"])
        if isinstance(content, bytes):
            content = WeChatDB._friendly_content(content, mtype)
        # 如果内容是占位符且有 compress_content，尝试使用 compress_content
        placeholder = "[%s]" % mtype
        if isinstance(content, str) and not content.strip():
            content = placeholder   # 空正文（表情/贴纸类）给类型占位，避免看起来“丢消息”
        if content == placeholder:
            try:
                cc = r["compress_content"]
            except (KeyError, IndexError):
                cc = None
            if isinstance(cc, bytes) and cc:
                cc_text = WeChatDB._friendly_content(cc, mtype)
                if cc_text != placeholder:
                    content = cc_text
            elif isinstance(cc, str) and cc.strip():
                content = cc.strip()
        sender_id = r["real_sender_id"]
        sender_username = ""
        if is_group is None:
            is_group = str(user or "").endswith("@chatroom")
        # Check embedded ``username:\n`` prefix FIRST on group rows: on multi-shard accounts,
        # real_sender_id 2/3 can belong to another member in shard N, so an explicit non-self
        # prefix is always authoritative over numeric real_sender_id heuristics.
        if is_group:
            prefix_user, stripped_body = self._split_group_sender_prefix(content)
            self_wxid = str(getattr(self, "wxid", "") or "").strip()
            if prefix_user:
                content = stripped_body
                if self_wxid and prefix_user == self_wxid:
                    is_self = True
                else:
                    sender_username = prefix_user
                    is_self = False
            else:
                is_self = sender_id in (2, "2", 3, "3")
        else:
            is_self = False
            if sender_id and sender_id not in (2, "2"):
                try:
                    sender_int = int(sender_id)
                except (TypeError, ValueError):
                    sender_int = None
                if sender_int is not None:
                    sender_index = self._sender_id_index()
                    sender_username = sender_index.get(sender_int, "")
            if not sender_username and sender_id in (2, "2", 3, "3"):
                is_self = True
        if mtype == "文件/链接/卡片" and isinstance(content, str):
            if "<appmsg" in content or "<appmsg" in content[:4096].lower():
                parsed_type, parsed_text = _parse_appmsg_xml(content)
                if parsed_type and parsed_text:
                    mtype = parsed_type
                    content = parsed_text
        return {
            "local_id": r["local_id"],
            "server_id": r["server_id"],
            "type": mtype,
            "sender_id": sender_id,
            "sender_username": sender_username,
            "is_self": is_self,
            "create_time": r["create_time"],
            "content": content,
            "sort_seq": r["sort_seq"],
        }

    @staticmethod
    def _friendly_content(content: bytes, mtype) -> str:
        # Fast-path zstd magic check BEFORE decode('utf-8') to avoid raising UnicodeDecodeError on every compressed row.
        if content[:4] == b"\x28\xb5\x2f\xfd":
            zstd = _get_zstd_module()
            if zstd is not None:
                text = _zstd_decompress(zstd, content)
                if text:
                    return text
            text = _extract_text_from_blob(content)
            if text:
                return text
            return "[%s]" % mtype
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            if mtype == "图片":
                md5 = _IMG_MD5_RE.search(content)
                if md5:
                    return "[图片 md5=%s]" % md5.group(1).decode()
            return "[%s]" % mtype
        # 去除二进制填充
        cleaned = text.strip()
        if cleaned:
            # 尝试提取文本（处理容器头+明文+填充的格式）
            if b"\x01\x00" in content:
                parts = cleaned.split("\x01")
                cleaned = parts[0].strip()
            return cleaned if cleaned else "[%s]" % mtype
        return "[%s]" % mtype

    def get_sessions(self, limit: int = 100) -> List[dict]:
        """会话列表（来自 session.db）"""
        sessions = []
        for rel, path, _ in self._db_files:
            if os.path.basename(path).casefold() != "session.db":
                continue
            conn = self._open(rel)
            try:
                session_table = self._table_name(conn, "SessionTable", "session_table", "session")
                if not session_table:
                    rows = []
                else:
                    cols = self._table_columns(conn, session_table)
                    u_col = self._pick_column(cols, "username", "user_name")
                    if not u_col:
                        rows = []
                    else:
                        unread_col = self._pick_column(cols, "unread_count", "unreadcount")
                        summary_col = self._pick_column(cols, "summary", "digest")
                        ts_col = self._pick_column(cols, "last_timestamp", "sort_timestamp", "last_time")
                        sort_col = self._pick_column(cols, "sort_timestamp", "last_timestamp")
                        sender_col = self._pick_column(cols, "last_msg_sender", "lastmsgsender")
                        disp_col = self._pick_column(cols, "last_sender_display_name", "lastsenderdisplayname")
                        hidden_col = self._pick_column(cols, "is_hidden", "ishidden")
                        tbl_q = self._quote_identifier(session_table)
                        sel = ", ".join([
                            f"{self._quote_identifier(u_col)} AS username",
                            f"{self._quote_identifier(unread_col)} AS unread_count" if unread_col else "0 AS unread_count",
                            f"{self._quote_identifier(summary_col)} AS summary" if summary_col else "'' AS summary",
                            f"{self._quote_identifier(ts_col)} AS last_timestamp" if ts_col else "0 AS last_timestamp",
                            f"{self._quote_identifier(sender_col)} AS last_msg_sender" if sender_col else "'' AS last_msg_sender",
                            f"{self._quote_identifier(disp_col)} AS last_sender_display_name" if disp_col else "'' AS last_sender_display_name",
                        ])
                        where_sql = f" WHERE {self._quote_identifier(hidden_col)}=0" if hidden_col else ""
                        order_sql = f" ORDER BY {self._quote_identifier(sort_col)} DESC" if sort_col else ""
                        rows = conn.execute(
                            f"SELECT {sel} FROM {tbl_q}{where_sql}{order_sql} LIMIT ?",
                            (limit,),
                        ).fetchall()
            finally:
                conn.close()
            for r in rows:
                sessions.append({
                    "username": r["username"],
                    "unread": r["unread_count"],
                    "summary": r["summary"],
                    "last_time": r["last_timestamp"],
                    "last_sender": r["last_sender_display_name"] or r["last_msg_sender"],
                })
            break
        return sessions

    def search_contact(self, keyword: str) -> List[dict]:
        """按昵称/备注/微信号搜索联系人"""
        results = []
        for rel, path, _ in self._db_files:
            if os.path.basename(path).casefold() != "contact.db":
                continue
            conn = self._open(rel)
            try:
                rows = conn.execute(
                    "SELECT username, nick_name, remark FROM contact "
                    "WHERE nick_name LIKE ? OR remark LIKE ? OR username LIKE ? "
                    "OR alias LIKE ? LIMIT 50",
                    ("%" + keyword + "%",) * 4,
                ).fetchall()
            finally:
                conn.close()
            for r in rows:
                results.append({
                    "username": r["username"],
                    "nick_name": r["nick_name"],
                    "remark": r["remark"],
                })
            break
        return results

    def get_nickname(self, user: str) -> str:
        """通过微信号查微信昵称（群聊展示不使用本机通讯录备注）"""
        return self.get_nicknames([user]).get(user, user)

    def get_nicknames(self, users) -> Dict[str, str]:
        """Resolve many WeChat nicknames with one contact database open."""
        wanted = list(dict.fromkeys(
            str(user).strip() for user in users if str(user).strip()
        ))
        if not wanted:
            return {}
        result = {user: user for user in wanted}
        conn = self._contact_conn()
        if conn is None:
            return result
        try:
            table = self._table_name(conn, "contact")
            columns = self._table_columns(conn, table) if table else set()
            username_col = self._pick_column(columns, "username", "user_name")
            nickname_col = self._pick_column(columns, "nick_name", "nickname")
            if not table or not username_col or not nickname_col:
                return result
            table_q = self._quote_identifier(table)
            username_q = self._quote_identifier(username_col)
            nickname_q = self._quote_identifier(nickname_col)
            for start in range(0, len(wanted), 500):
                chunk = wanted[start:start + 500]
                placeholders = ",".join("?" * len(chunk))
                rows = conn.execute(
                    f"SELECT {username_q} AS username, {nickname_q} AS nick_name "
                    f"FROM {table_q} WHERE {username_q} IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for row in rows:
                    username = str(row["username"] or "").strip()
                    nickname = str(row["nick_name"] or "").replace("\x00", "").strip()
                    if username:
                        result[username] = nickname or username
        finally:
            conn.close()
        return result

    def username_by_nickname(self, nickname: str) -> Optional[str]:
        """通过昵称/备注反查微信号（contact.db）。

        返回第一个 remark 或 nick_name 与给定昵称**精确相等**的 contact
        username；找不到返回 None。
        """
        nickname = (nickname or '').strip()
        if not nickname:
            return None
        conn = self._contact_conn()
        if not conn:
            return None
        try:
            rows = conn.execute(
                "SELECT username, nick_name, remark FROM contact "
                "WHERE remark=? OR nick_name=?",
                (nickname, nickname),
            ).fetchall()
        finally:
            conn.close()
        for row in rows:
            disp = row["remark"] or row["nick_name"]
            if disp == nickname:
                return row["username"]
        return None

    # ------------------------------------------------------------------
    # 群成员（contact.db 读取，无需 UI）
    # ------------------------------------------------------------------
    def _contact_conn(self) -> Optional[sqlite3.Connection]:
        """打开 contact.db（调用方负责 close）；失败返回 None。"""
        for rel, path, _ in self._db_files:
            if os.path.basename(path).casefold() != "contact.db":
                continue
            try:
                return self._open(rel)
            except Exception:
                return None
        return None

    @staticmethod
    def _table_name(conn: sqlite3.Connection, *candidates: str) -> str:
        """Resolve table spelling/casing used by a particular WeChat build."""
        if len(candidates) == 1:
            exact = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                (str(candidates[0]),),
            ).fetchone()
            if exact:
                return str(exact[0])
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        names = {str(row[0]).casefold(): str(row[0]) for row in rows}
        for candidate in candidates:
            found = names.get(str(candidate).casefold())
            if found:
                return found
        return ""

    @staticmethod
    def _quote_identifier(value: str) -> str:
        return '"' + str(value).replace('"', '""') + '"'

    @staticmethod
    def _pick_column(columns: set, *candidates: str) -> str:
        """Resolve common snake/camel-case column spelling changes (O(1) exact-match fast path)."""
        for candidate in candidates:
            if candidate in columns:
                return candidate
        folded = {str(column).casefold(): str(column) for column in columns}
        compact = {
            _COMPACT_COL_RE.sub("", str(column).casefold()): str(column)
            for column in columns
        }
        for candidate in candidates:
            found = folded.get(str(candidate).casefold())
            if found:
                return found
            found = compact.get(_COMPACT_COL_RE.sub("", str(candidate).casefold()))
            if found:
                return found
        return ""

    @classmethod
    def _table_columns(cls, conn: sqlite3.Connection, table: str) -> set:
        """Return a table's columns without assuming one WeChat 4.x schema."""
        table_str = str(table or "")
        if re.fullmatch(r"[A-Za-z0-9_]+", table_str):
            direct = conn.execute(
                f"PRAGMA table_info({cls._quote_identifier(table_str)})"
            ).fetchall()
            if direct:
                return {row[1] for row in direct}
        actual = cls._table_name(conn, table_str)
        if not actual:
            return set()
        quoted = cls._quote_identifier(actual)
        return {row[1] for row in conn.execute(f"PRAGMA table_info({quoted})").fetchall()}

    @classmethod
    def _message_projection(
        cls, conn: sqlite3.Connection, table: str, *, columns: Optional[set] = None,
        include_media_cols: bool = True,
    ) -> str:
        """Build a projection that tolerates optional message columns.

        Some WeChat 4.x builds omit media-only columns from older shards. Text
        reads only require the six core columns; projecting NULL/0 for optional
        fields prevents one such shard from making the whole chat unreadable.
        Setting ``include_media_cols=False`` skips reading bulky unused XML/BLOB
        ``source`` and ``packed_info_data`` overflow pages on 100K+ row text scans.
        """
        if columns is None:
            columns = cls._table_columns(conn, table)
        required = (
            "local_id", "local_type", "real_sender_id", "create_time",
            "message_content", "sort_seq",
        )
        missing = [name for name in required if not cls._pick_column(columns, name)]
        if missing:
            raise sqlite3.DatabaseError(
                "消息表缺少必要字段 %s: %s" % (", ".join(missing), table)
            )

        def expression(name: str, default: str = "NULL") -> str:
            actual = cls._pick_column(columns, name)
            if not actual:
                return f"{default} AS {name}"
            return f"{cls._quote_identifier(actual)} AS {name}"

        return ", ".join([
            expression("local_id"), expression("local_type"),
            expression("real_sender_id"), expression("create_time"),
            expression("message_content"),
            expression("source") if include_media_cols else "NULL AS source",
            expression("packed_info_data") if include_media_cols else "NULL AS packed_info_data",
            expression("compress_content"),
            expression("server_id", "0"), expression("sort_seq"),
        ])

    @classmethod
    def _message_sql_fragment(
        cls, conn: sqlite3.Connection, table: str, fragment: str,
        *, columns: Optional[set] = None,
    ) -> str:
        """Translate canonical message fields to a build's actual spelling."""
        if not fragment:
            return ""
        if columns is None:
            columns = cls._table_columns(conn, table)
        translated = str(fragment)
        for canonical in (
            "packed_info_data", "compress_content", "message_content",
            "real_sender_id", "create_time", "local_type", "server_id",
            "sort_seq", "local_id", "source",
        ):
            actual = cls._pick_column(columns, canonical)
            if actual and actual != canonical:
                translated = re.sub(
                    rf"\b{re.escape(canonical)}\b",
                    cls._quote_identifier(actual), translated,
                    flags=re.IGNORECASE,
                )
        return translated

    def get_groups(self, *, include_members: bool = True) -> List[dict]:
        """列出所有群聊。

        Args:
            include_members: 为 False 时仅聚合各群成员数，跳过加载全量联系人详情，
                适合仅展示群列表和成员数量的连接阶段。

        Returns:
            List[dict]，每条：username(群 wxid), name(群名), owner(群主 wxid),
            member_count(成员数), members(List[dict] 成员详情，见 get_group_members)。
        """
        room_by_id = {}
        members = []
        member_counts_by_room: Dict[object, int] = {}
        contact = {}
        room_names = {}
        conn = self._contact_conn()
        if conn is not None:
            try:
                contact_table = self._table_name(conn, "contact")
                contact_columns = self._table_columns(conn, contact_table) if contact_table else set()
                contact_id_col = self._pick_column(contact_columns, "id")
                contact_username_col = self._pick_column(
                    contact_columns, "username", "user_name"
                )
                contact_nick_col = self._pick_column(
                    contact_columns, "nick_name", "nickname"
                )
                contact_remark_col = self._pick_column(contact_columns, "remark")
                if contact_table and contact_username_col:
                    username_q = self._quote_identifier(contact_username_col)
                    nick_expr = (
                        f"{self._quote_identifier(contact_nick_col)} AS nick_name"
                        if contact_nick_col else "'' AS nick_name"
                    )
                    for row in conn.execute(
                        f"SELECT {username_q} AS username, {nick_expr} "
                        f"FROM {self._quote_identifier(contact_table)} "
                        f"WHERE {username_q} LIKE '%@chatroom'"
                    ).fetchall():
                        room_names[row["username"]] = row["nick_name"] or row["username"]

                room_table = self._table_name(conn, "chat_room", "chatroom")
                room_columns = self._table_columns(conn, room_table) if room_table else set()
                room_id_col = self._pick_column(room_columns, "id")
                room_username_col = self._pick_column(
                    room_columns, "username", "user_name"
                )
                room_owner_col = self._pick_column(room_columns, "owner")
                room_ext_col = self._pick_column(
                    room_columns, "ext_buffer", "extbuffer"
                )
                member_table = self._table_name(
                    conn, "chatroom_member", "chat_room_member"
                )
                member_columns = self._table_columns(conn, member_table) if member_table else set()
                member_room_col = self._pick_column(member_columns, "room_id", "roomid")
                member_id_col = self._pick_column(member_columns, "member_id", "memberid")
                has_member_counts_table = bool(member_table and member_room_col and member_id_col)
                if room_table and room_id_col and room_username_col:
                    owner_expr = (
                        f"{self._quote_identifier(room_owner_col)} AS owner"
                        if room_owner_col else "'' AS owner"
                    )
                    # Skip reading 20-80 MB of chat_room.ext_buffer overflow pages on connect
                    # when include_members=False and chatroom_member can provide member counts.
                    fetch_ext_inline = bool(room_ext_col and (include_members or not has_member_counts_table))
                    ext_expr = (
                        f"{self._quote_identifier(room_ext_col)} AS ext_buffer"
                        if fetch_ext_inline else "NULL AS ext_buffer"
                    )
                    rooms = conn.execute(
                        f"SELECT {self._quote_identifier(room_id_col)} AS id, "
                        f"{self._quote_identifier(room_username_col)} AS username, "
                        f"{owner_expr}, {ext_expr} FROM "
                        f"{self._quote_identifier(room_table)}"
                    ).fetchall()
                    room_by_id = {
                        row["id"]: {
                            "id": row["id"], "username": row["username"],
                            "owner": row["owner"] or "",
                            "ext_buffer": row["ext_buffer"],
                        }
                        for row in rooms if row["username"]
                    }

                if room_by_id and has_member_counts_table:
                    room_ids = list(room_by_id.keys())
                    member_table_q = self._quote_identifier(member_table)
                    member_room_q = self._quote_identifier(member_room_col)
                    member_id_q = self._quote_identifier(member_id_col)
                    if not include_members:
                        for start in range(0, len(room_ids), 500):
                            chunk = room_ids[start:start + 500]
                            placeholders = ",".join("?" * len(chunk))
                            for row in conn.execute(
                                f"SELECT {member_room_q} AS room_id, COUNT(*) AS cnt "
                                f"FROM {member_table_q} WHERE {member_room_q} IN ({placeholders}) "
                                f"GROUP BY {member_room_q}",
                                tuple(chunk),
                            ).fetchall():
                                member_counts_by_room[row["room_id"]] = int(row["cnt"] or 0)
                        if room_ext_col:
                            zero_ids = [rid for rid in room_ids if member_counts_by_room.get(rid, 0) == 0]
                            for start in range(0, len(zero_ids), 500):
                                chunk = zero_ids[start:start + 500]
                                placeholders = ",".join("?" * len(chunk))
                                for row in conn.execute(
                                    f"SELECT {self._quote_identifier(room_id_col)} AS id, "
                                    f"{self._quote_identifier(room_ext_col)} AS ext_buffer "
                                    f"FROM {self._quote_identifier(room_table)} "
                                    f"WHERE {self._quote_identifier(room_id_col)} IN ({placeholders})",
                                    tuple(chunk),
                                ).fetchall():
                                    if row["id"] in room_by_id:
                                        room_by_id[row["id"]]["ext_buffer"] = row["ext_buffer"]
                    else:
                        for start in range(0, len(room_ids), 500):
                            chunk = room_ids[start:start + 500]
                            placeholders = ",".join("?" * len(chunk))
                            members.extend(
                                conn.execute(
                                    f"SELECT {member_room_q} AS room_id, "
                                    f"{member_id_q} AS member_id "
                                    f"FROM {member_table_q} WHERE "
                                    f"{member_room_q} IN ({placeholders})",
                                    tuple(chunk),
                                ).fetchall()
                            )
                        member_ids = sorted({item["member_id"] for item in members})
                        if member_ids and contact_table and contact_id_col and contact_username_col:
                            nick_expr = (
                                f"{self._quote_identifier(contact_nick_col)} AS nick_name"
                                if contact_nick_col else "'' AS nick_name"
                            )
                            remark_expr = (
                                f"{self._quote_identifier(contact_remark_col)} AS remark"
                                if contact_remark_col else "'' AS remark"
                            )
                            contact_table_q = self._quote_identifier(contact_table)
                            contact_id_q = self._quote_identifier(contact_id_col)
                            contact_user_q = self._quote_identifier(contact_username_col)
                            for start in range(0, len(member_ids), 500):
                                chunk = member_ids[start:start + 500]
                                mp = ",".join("?" * len(chunk))
                                rows = conn.execute(
                                    f"SELECT {contact_id_q} AS id, "
                                    f"{contact_user_q} AS username, "
                                    f"{nick_expr}, {remark_expr} FROM "
                                    f"{contact_table_q} WHERE "
                                    f"{contact_id_q} IN ({mp})",
                                    tuple(chunk),
                                ).fetchall()
                                for row in rows:
                                    contact[row["id"]] = row
            finally:
                conn.close()

        # Some WeChat 4.x builds keep active rooms in SessionTable even when
        # chat_room is absent or has not yet been populated. Use it only as a
        # same-account fallback and resolve names from contact when possible.
        session_rooms = set()
        for rel, path, _ in self._db_files:
            if os.path.basename(path).casefold() != "session.db":
                continue
            session_conn = None
            try:
                session_conn = self._open(rel)
                session_table = self._table_name(
                    session_conn, "SessionTable", "session_table", "session"
                )
                columns = self._table_columns(session_conn, session_table) if session_table else set()
                username_col = self._pick_column(columns, "username", "user_name")
                if session_table and username_col:
                    username_q = self._quote_identifier(username_col)
                    session_rooms.update(
                        row[0] for row in session_conn.execute(
                            f"SELECT {username_q} FROM "
                            f"{self._quote_identifier(session_table)} "
                            f"WHERE {username_q} LIKE '%@chatroom'"
                        ).fetchall() if row[0]
                    )
            except (RuntimeError, sqlite3.DatabaseError):
                pass
            finally:
                if session_conn is not None:
                    session_conn.close()
            break

        members_by_room: Dict[object, List[object]] = {}
        if include_members:
            for m in members:
                members_by_room.setdefault(m["room_id"], []).append(m["member_id"])

        groups = []
        for rid, room in room_by_id.items():
            ms = []
            if include_members:
                for member_id in members_by_room.get(rid, ()):
                    c = contact.get(member_id)
                    if c is None:
                        continue
                    ms.append({
                        "username": c["username"],
                        "nick_name": c["nick_name"],
                        "remark": c["remark"],
                        "is_owner": bool(room["owner"] and c["username"] == room["owner"]),
                    })
                ext_cnt = (
                    len(_chatroom_member_name_index(room.get("ext_buffer")))
                    if not ms and room.get("ext_buffer") else 0
                )
                member_count = max(len(ms), ext_cnt)
            else:
                cnt_from_table = member_counts_by_room.get(rid, 0)
                if cnt_from_table > 0:
                    member_count = cnt_from_table
                else:
                    member_count = (
                        len(_chatroom_member_name_index(room.get("ext_buffer")))
                        if room.get("ext_buffer") else 0
                    )
            groups.append({
                "username": room["username"],
                "name": room_names.get(room["username"], room["username"]),
                "owner": room["owner"],
                "member_count": member_count,
                "members": ms,
            })
        known = {item["username"] for item in groups}
        for username in sorted((set(room_names) | session_rooms) - known):
            groups.append({
                "username": username,
                "name": room_names.get(username, username),
                "owner": "",
                "member_count": 0,
                "members": [],
            })
        return groups

    def group_name_to_id(self, name: str) -> Optional[str]:
        """按群名查找群 wxid（形如 ``xxx@chatroom``）；找不到返回 None。

        精确匹配优先，其次做「子串包含」的宽松匹配（可能返回多个，取第一个）。
        """
        conn = self._contact_conn()
        if not conn:
            return None
        try:
            rows = conn.execute(
                "SELECT username, nick_name FROM contact "
                "WHERE username LIKE '%@chatroom'").fetchall()
        finally:
            conn.close()
        exact = None
        fuzzy = []
        for r in rows:
            nm = r["nick_name"] or r["username"]
            if nm == name:
                exact = r["username"]
            elif name and name in nm:
                fuzzy.append(r["username"])
            elif nm == r["username"] and name in nm:  # 无群名时按 username 兜底
                fuzzy.append(r["username"])
        return exact or (fuzzy[0] if fuzzy else None)

    def group_id_to_name(self, chatroom_wxid: str) -> Optional[str]:
        """按群 wxid 查群名；找不到返回 None。"""
        conn = self._contact_conn()
        if not conn:
            return None
        try:
            r = conn.execute(
                "SELECT nick_name, username FROM contact "
                "WHERE username=? LIMIT 1", (chatroom_wxid,),
            ).fetchone()
        finally:
            conn.close()
        if not r:
            return None
        return r["nick_name"] or r["username"]

    def get_group_members(self, chatroom_wxid: str) -> List[dict]:
        """枚举指定群聊的成员列表（静态读库，可轮询）。

        Args:
            chatroom_wxid: 群 wxid（形如 ``xxx@chatroom``）。

        Returns:
            List[dict]，每条：username(wxid/微信号), nick_name, remark,
            is_owner(是否群主)。按 username 排序。
        """
        conn = self._contact_conn()
        if not conn:
            return []
        rows = []
        owner = ""
        member_names: Dict[str, str] = {}
        try:
            room_table = self._table_name(conn, "chat_room", "chatroom")
            if not room_table:
                return []
            room_columns = self._table_columns(conn, room_table)
            room_id_col = self._pick_column(room_columns, "id")
            room_username_col = self._pick_column(room_columns, "username", "user_name")
            if not room_id_col or not room_username_col:
                return []
            owner_col = self._pick_column(room_columns, "owner")
            ext_col = self._pick_column(room_columns, "ext_buffer", "extbuffer")
            room_table_q = self._quote_identifier(room_table)
            room_id_q = self._quote_identifier(room_id_col)
            room_username_q = self._quote_identifier(room_username_col)
            owner_expr = (
                f"{self._quote_identifier(owner_col)} AS owner"
                if owner_col else "'' AS owner"
            )
            ext_expr = (
                f"{self._quote_identifier(ext_col)} AS ext_buffer"
                if ext_col else "NULL AS ext_buffer"
            )
            room = conn.execute(
                f"SELECT {room_id_q} AS id, {owner_expr}, {ext_expr} "
                f"FROM {room_table_q} WHERE {room_username_q}=? LIMIT 1",
                (chatroom_wxid,),
            ).fetchone()
            if not room:
                return []
            owner = str(room["owner"] or "")
            member_names = _chatroom_member_name_index(room["ext_buffer"])

            member_table = self._table_name(
                conn, "chatroom_member", "chat_room_member"
            )
            contact_table = self._table_name(conn, "contact")
            member_columns = self._table_columns(conn, member_table) if member_table else set()
            contact_columns = self._table_columns(conn, contact_table) if contact_table else set()
            member_room_col = self._pick_column(member_columns, "room_id", "roomid")
            member_id_col = self._pick_column(member_columns, "member_id", "memberid")
            contact_id_col = self._pick_column(contact_columns, "id")
            contact_username_col = self._pick_column(
                contact_columns, "username", "user_name"
            )
            if all((
                member_table, contact_table, member_room_col, member_id_col,
                contact_id_col, contact_username_col,
            )):
                nick_col = self._pick_column(contact_columns, "nick_name", "nickname")
                remark_col = self._pick_column(contact_columns, "remark")
                nick_expr = (
                    f"c.{self._quote_identifier(nick_col)} AS nick_name"
                    if nick_col else "'' AS nick_name"
                )
                remark_expr = (
                    f"c.{self._quote_identifier(remark_col)} AS remark"
                    if remark_col else "'' AS remark"
                )
                rows = conn.execute(
                    f"SELECT m.{self._quote_identifier(member_id_col)} AS member_id, "
                    f"c.{self._quote_identifier(contact_username_col)} AS username, "
                    f"{nick_expr}, {remark_expr} "
                    f"FROM {self._quote_identifier(member_table)} m "
                    f"LEFT JOIN {self._quote_identifier(contact_table)} c "
                    f"ON c.{self._quote_identifier(contact_id_col)}="
                    f"m.{self._quote_identifier(member_id_col)} "
                    f"WHERE m.{self._quote_identifier(member_room_col)}=? "
                    f"AND c.{self._quote_identifier(contact_username_col)} IS NOT NULL",
                    (room["id"],),
                ).fetchall()

            # ext_buffer can contain members that have not yet appeared in
            # chatroom_member. Resolve all of them in one query, never via
            # contact.remark, so newly joined users get the correct fallback.
            known_rows = {str(row["username"] or "") for row in rows}
            missing_users = [user for user in member_names if user not in known_rows]
            if missing_users and contact_table and contact_username_col:
                nick_col = self._pick_column(contact_columns, "nick_name", "nickname")
                nick_expr = (
                    f"{self._quote_identifier(nick_col)} AS nick_name"
                    if nick_col else "'' AS nick_name"
                )
                for start in range(0, len(missing_users), 500):
                    chunk = missing_users[start:start + 500]
                    placeholders = ",".join("?" * len(chunk))
                    rows += conn.execute(
                        f"SELECT 0 AS member_id, "
                        f"{self._quote_identifier(contact_username_col)} AS username, "
                        f"{nick_expr}, '' AS remark FROM "
                        f"{self._quote_identifier(contact_table)} WHERE "
                        f"{self._quote_identifier(contact_username_col)} "
                        f"IN ({placeholders})",
                        tuple(chunk),
                    ).fetchall()
        finally:
            conn.close()
        members = []
        for r in rows:
            username = str(r["username"] or "").strip()
            if not username:
                continue
            members.append({
                "username": username,
                "display_name": member_names.get(username, ""),
                "nick_name": r["nick_name"],
                "remark": r["remark"],
                "is_owner": bool(owner and username == owner),
            })
        known = {item["username"] for item in members}
        for username, display_name in member_names.items():
            if username not in known:
                members.append({
                    "username": username, "display_name": display_name,
                    "nick_name": "", "remark": "",
                    "is_owner": bool(owner and username == owner),
                })
        members.sort(key=lambda x: x["username"])
        return members

    def get_group_member_watcher(self, chatroom_wxid: str) -> "GroupMemberWatcher":
        """为指定群创建成员变动监测器（见 GroupMemberWatcher）。"""
        return GroupMemberWatcher(self, chatroom_wxid)

    # ------------------------------------------------------------------
    # 历史消息全量导出
    # ------------------------------------------------------------------
    def _build_md5_index(self) -> Dict[str, str]:
        """会话 md5 → 用户名 反查表（来自 contact/session）"""
        idx: Dict[str, str] = {}
        for rel, path, _ in self._db_files:
            base = os.path.basename(path)
            if base not in ("contact.db", "session.db"):
                continue
            conn = self._open(rel)
            try:
                if base == "contact.db":
                    rows = conn.execute("SELECT username FROM contact")
                else:
                    rows = conn.execute("SELECT username FROM SessionTable")
                for (u,) in rows:
                    if u:
                        idx.setdefault(_md5_hex(u.encode()), u)
            finally:
                conn.close()
        return idx

    def _nickname_index(self) -> Dict[str, str]:
        idx = {}
        for rel, path, _ in self._db_files:
            if os.path.basename(path).casefold() != "contact.db":
                continue
            conn = self._open(rel)
            try:
                for u, n, r in conn.execute(
                    "SELECT username, nick_name, remark FROM contact"
                ):
                    idx[u] = r or n or u
            finally:
                conn.close()
            break
        return idx

    def _sender_id_index(self) -> Dict[int, str]:
        """Legacy non-group sender index from message_resource.SenderName2Id.

        Current WeChat 4.x group ``real_sender_id`` values are not stable table
        rowids; group messages must use their embedded ``username:\n`` prefix.
        """
        if hasattr(self, '_sender_id_cache') and self._sender_id_cache is not None:
            return self._sender_id_cache
        idx: Dict[int, str] = {}
        for rel, path, _ in self._db_files:
            if os.path.basename(path).casefold() != "message_resource.db":
                continue
            # Never crash 1-on-1 private chat reads if message_resource.db was skipped by early-stop key scan.
            keys = getattr(self, "_keys", None)
            if isinstance(keys, dict) and rel not in keys:
                break
            conn = None
            try:
                conn = self._open(rel)
                for rid, u in conn.execute(
                    "SELECT rowid, user_name FROM SenderName2Id"
                ):
                    if u:
                        idx[int(rid)] = u
            except (RuntimeError, sqlite3.Error, OSError):
                pass
            finally:
                if conn is not None:
                    conn.close()
            break
        self._sender_id_cache = idx
        return idx

    def _resolve_sender(self, sender_id, sender_index, nicks, self_nick) -> str:
        if sender_id in (2, "2"):
            return self_nick
        if isinstance(sender_id, int):
            u = sender_index.get(sender_id)
            if u:
                return nicks.get(u, u)
        u = str(sender_id)
        return nicks.get(u, u)

    @staticmethod
    def _msg_type_name(t: int):
        """消息类型显示名；兼容微信 4.x 的资源包装类型（低字节为真实类型）"""
        if t in MSG_TYPE_NAMES:
            return MSG_TYPE_NAMES[t]
        if isinstance(t, int) and t > 0xFFFF:
            # 4.x 复合码：低 32 位才是真实类型
            # （例：57<<32|49 → 49；17<<32|11000 → 11000 动画表情）
            base = t & 0xFFFFFFFF
            if base in MSG_TYPE_NAMES:
                return MSG_TYPE_NAMES[base]
            if (base & 0xFF) in MSG_TYPE_NAMES:
                return MSG_TYPE_NAMES[base & 0xFF]
        return t

    def _export_row(self, r, mtype_names) -> dict:
        content = r["message_content"]
        mtype = mtype_names.get(r["local_type"], self._msg_type_name(r["local_type"]))
        md5 = None
        if isinstance(content, bytes):
            content = self._friendly_content(content, mtype)
        pi = r["packed_info_data"]
        if pi:
            try:
                md5 = re.search(rb"([0-9a-fA-F]{32})", pi)
                md5 = md5.group(1).decode().lower() if md5 else None
            except TypeError:
                md5 = None
        return {
            "local_id": r["local_id"],
            "type": mtype,
            "type_code": r["local_type"],
            "sender_id": r["real_sender_id"],
            "create_time": r["create_time"],
            "content": content,
            "server_id": r["server_id"],
            "md5": md5,
            "sort_seq": r["sort_seq"],
        }

    def list_message_chats(self) -> List[dict]:
        """所有含消息的会话（md5、用户名、昵称、消息数）"""
        tables: Dict[str, int] = {}
        for rel in self._message_dbs():
            conn = self._open(rel)
            try:
                rows = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                )
                for t in rows:
                    key = t[0][4:]
                    try:
                        cnt = conn.execute(
                            "SELECT count(*) FROM %s" % t[0]
                        ).fetchone()[0]
                        tables[key] = tables.get(key, 0) + cnt
                    except sqlite3.DatabaseError:
                        continue
            finally:
                conn.close()
        idx = self._build_md5_index()
        nicks = self._nickname_index()
        out = []
        for md5, cnt in tables.items():
            user = idx.get(md5, md5)
            out.append({
                "md5": md5,
                "username": user,
                "name": nicks.get(user, user),
                "message_count": cnt,
            })
        out.sort(key=lambda x: -x["message_count"])
        return out

    def export_history(
        self,
        out_path: str,
        fmt: str = "json",
        users: Optional[List[str]] = None,
        limit_per_chat: Optional[int] = None,
        progress: Optional[callable] = None,
    ) -> dict:
        """导出历史消息到 JSON 或 SQLite。

        :param out_path: 输出文件路径（json 或 .db/.sqlite）
        :param fmt: "json" 或 "sqlite"
        :param users: 指定会话（用户名或 md5），None 导出全部
        :param limit_per_chat: 每会话最多导出条数（按 sort_seq 升序保留最新）
        :param progress: 回调 (chat_index, total_chats, chat_name)
        :return: {"chats": n, "messages": total, "out": out_path}
        """
        if fmt not in ("json", "sqlite"):
            raise ValueError("fmt 仅支持 json/sqlite")
        idx = self._build_md5_index()
        nicks = self._nickname_index()
        self_info = self.get_self_info()
        sender_index = self._sender_id_index()
        target_md5s = None
        if users:
            target_md5s = {
                u if re.fullmatch(r"[0-9a-f]{32}", u) else _md5_hex(u.encode())
                for u in users
            }

        # md5 -> [(conn, table), ...] 按消息库聚合（会话跨分库分片）
        buckets: Dict[str, list] = {}
        all_conns: List[sqlite3.Connection] = []
        try:
            for rel in self._message_dbs():
                conn = self._open(rel)
                all_conns.append(conn)
                tabs = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                ).fetchall()
                for (t,) in tabs:
                    md5 = t[4:]
                    if target_md5s is not None and md5 not in target_md5s:
                        continue
                    buckets.setdefault(md5, []).append((conn, t))
            total = 0
            chat_info = []
            order = sorted(buckets.keys())
            for i, md5 in enumerate(order):
                user = idx.get(md5, md5)
                name = nicks.get(user, user)
                if progress:
                    progress(i, len(order), name)
                rows = []
                for conn, table in buckets[md5]:
                    try:
                        rows += conn.execute(
                            "SELECT local_id, local_type, server_id, real_sender_id, "
                            "create_time, message_content, packed_info_data, sort_seq "
                            "FROM %s" % table
                        ).fetchall()
                    except sqlite3.DatabaseError:
                        continue
                if not rows:
                    continue
                rows.sort(key=lambda r: (r["sort_seq"], r["local_id"]))
                if limit_per_chat:
                    rows = rows[-limit_per_chat:]
                msgs = [
                    dict(
                        self._export_row(r, MSG_TYPE_NAMES),
                        sender_name=self._resolve_sender(
                            r["real_sender_id"], sender_index, nicks,
                            self_info.get("nick_name", "我"),
                        ),
                    )
                    for r in rows
                ]
                total += len(msgs)
                chat_info.append({
                    "md5": md5,
                    "username": user,
                    "name": name,
                    "messages": msgs,
                })
            if fmt == "json":
                payload = {
                    "wxid": self.wxid,
                    "nick_name": self_info.get("nick_name", ""),
                    "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "chats": [],
                    "messages": [],
                }
                for c in chat_info:
                    payload["chats"].append({
                        "md5": c["md5"],
                        "username": c["username"],
                        "name": c["name"],
                        "message_count": len(c["messages"]),
                    })
                    for m in c["messages"]:
                        payload["messages"].append(
                            dict(m, chat=c["username"])
                        )
                with open(out_path, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=1)
            else:
                conn = sqlite3.connect(out_path)
                try:
                    conn.execute(
                        "CREATE TABLE chats(md5 TEXT PRIMARY KEY, username TEXT, "
                        "name TEXT, message_count INT)"
                    )
                    conn.execute(
                        "CREATE TABLE messages(username TEXT, local_id INT, "
                        "type TEXT, type_code INT, sender_id TEXT, sender_name TEXT, "
                        "create_time INT, content TEXT, server_id INT, md5 TEXT, "
                        "sort_seq INT)"
                    )
                    for c in chat_info:
                        conn.execute(
                            "INSERT INTO chats VALUES(?,?,?,?)",
                            (c["md5"], c["username"], c["name"], len(c["messages"])),
                        )
                        conn.executemany(
                            "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            [(
                                c["username"], m["local_id"], m["type"], m["type_code"],
                                str(m["sender_id"]), m["sender_name"], m["create_time"],
                                m["content"], m["server_id"], m["md5"], m["sort_seq"],
                            ) for m in c["messages"]],
                        )
                    conn.commit()
                finally:
                    conn.close()
            return {"chats": len(chat_info), "messages": total, "out": out_path}
        finally:
            for conn in all_conns:
                try:
                    conn.close()
                except Exception:
                    pass


def list_accounts(db_dir: Optional[str] = None) -> List[dict]:
    """扫描数据目录下的所有微信账号目录。

    返回: [{"account": "wxid_xxx_abcd", "wxid": "wxid_xxx",
            "path": ..., "last_activity": mtime, "self_nick": 昵称或空}]
    """
    db_dir = db_dir or auto_detect_db_dir()
    if not db_dir:
        return []
    out = []
    for d in _find_account_dirs(db_dir):
        recent = _account_last_activity(d)
        account = os.path.basename(d)
        out.append({
            "account": account,
            "wxid": re.sub(r"_\w{4}$", "", account),
            "path": d,
            "last_activity": recent,
        })
    out.sort(key=lambda x: -x["last_activity"])
    return out


class GroupMemberWatcher:
    """群成员变动监测器（只读，基于 contact.db 的 chatroom_member 关联）。

    记录一次成员快照，之后每次调用 ``poll()`` 对比当前成员，输出
    「新增 / 离群」差异。适合轮询监听群成员变动。

    用法::

        w = db.get_group_member_watcher("xxx@chatroom")
        snapshot = w.capture()          # 保存基线快照
        ...
        diff = w.poll()                 # 返回 {"joined": [...], "left": [...]}
        # diff 均空 => 无变动；否则可据此处理，并用 w.capture() 更新基线
    """

    def __init__(self, db: "WeChatDB", chatroom_wxid: str):
        self.db = db
        self.chatroom_wxid = chatroom_wxid
        self._baseline = None  # username set

    def _current(self) -> set:
        return {m["username"] for m in self.db.get_group_members(self.chatroom_wxid)}

    def capture(self) -> set:
        """读取当前成员并保存为基线快照；返回成员 username 集合。"""
        self._baseline = self._current()
        return set(self._baseline)

    @property
    def members(self) -> List[dict]:
        """当前成员列表（含昵称/备注/是否群主）。"""
        return self.db.get_group_members(self.chatroom_wxid)

    def poll(self) -> dict:
        """对比上次基线返回成员变动。

        Returns:
            dict: {"joined": [...], "left": [...]}，元素为成员 username。
        - 首次调用（无基线）时先建立基线并返回空差异。
        - 返回后不自动改基线；如需推进，显式调用 ``capture()``。
        """
        cur = self._current()
        if self._baseline is None:
            self._baseline = cur
            return {"joined": [], "left": []}
        joined = sorted(cur - self._baseline)
        left = sorted(self._baseline - cur)
        return {"joined": joined, "left": left}


_LISTENER_STOP = object()


class Listener:
    """新消息轮询监听器（只读，基于合并了 -wal 的消息库视图）。

    用法::

        listener = Listener(db, interval=1.0)
        listener.add_listener("filehelper", on_new_msg)
        listener.start()
        ...
        listener.stop()

    watermark 可持久化（json），下次启动不会重复推送。

    回调在独立工作线程中执行：每个被监听对象（会话）对应一条串行工作
    线程，保证同一会话内消息按序处理、不同会话间并行。轮询线程只负责
    读取数据库并分派任务，不会被慢回调（AI 调用/图片识别等）阻塞。
    """

    def __init__(self, db: "WeChatDB", interval: float = 1.0,
                 watermark: Optional[Dict[str, int]] = None,
                 watermark_file: Optional[str] = None,
                 max_retries: int = 3, retry_delay: float = 1.0,
                 persist_interval: float = 1.0):
        self.db = db
        self.interval = interval
        self.max_retries = max(0, int(max_retries))
        self.retry_delay = max(0.0, float(retry_delay))
        self.persist_interval = max(0.0, float(persist_interval))
        # 水位持久化文件：默认写入 db.workdir/listener_watermark.json（回调成功
        # 后节流落盘，重启不丢进度）；传 "" 可显式关闭落盘。
        if watermark_file is None:
            try:
                watermark_file = os.path.join(db.workdir, "listener_watermark.json")
            except Exception:
                watermark_file = ""
        self.watermark_file = watermark_file or ""
        self._watermark: Dict[str, int] = dict(watermark or {})
        if self.watermark_file:
            self._load_watermark()
        self._callbacks: Dict[str, List[callable]] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # 每会话一条串行工作线程：跨会话并行 + 会话内保序
        self._worker_queues: Dict[str, queue.Queue] = {}
        self._worker_threads: Dict[str, threading.Thread] = {}
        self._workers_lock = threading.Lock()
        # 已分派但回调尚未确认的边界（单调递增）：回调成功前不推进水位、
        # 也不重复分派同一条消息
        self._inflight: Dict[str, int] = {}
        self._wm_lock = threading.Lock()
        self._last_persist = 0.0

    def _load_watermark(self) -> None:
        """从持久化文件加载水位（与显式传入的水位取较大值，避免重复推送）。"""
        path = self.watermark_file
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        for k, v in data.items():
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
            if v > self._watermark.get(k, 0):
                self._watermark[k] = v

    def save_watermark(self, force: bool = False) -> None:
        """把当前水位原子落盘（默认节流；force=True 立即写）。"""
        path = self.watermark_file
        if not path:
            return
        now = time.time()
        if not force and now - self._last_persist < self.persist_interval:
            return
        with self._wm_lock:
            payload = dict(self._watermark)
            self._last_persist = now
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=0)
            os.replace(tmp, path)
        except OSError:
            pass

    def _commit_watermark(self, user: str, seq: Optional[int]) -> None:
        """回调确认（成功或重试耗尽）后单调推进该会话水位并落盘。"""
        if seq is None:
            return
        with self._wm_lock:
            if int(seq) <= self._watermark.get(user, 0):
                return
            self._watermark[user] = int(seq)
        self.save_watermark()

    def add_listener(self, user: str, callback: callable) -> None:
        """注册新消息回调：callback(msg: dict, listener)"""
        self._callbacks.setdefault(user, []).append(callback)
        if user not in self._watermark:
            msgs = self.db.get_messages(user, limit=1)
            self._watermark[user] = msgs[0]["sort_seq"] if msgs else 0

    def remove_listener(self, user: str, callback: callable) -> None:
        try:
            self._callbacks[user].remove(callback)
        except (KeyError, ValueError):
            pass

    def add_all(self, callback: callable, discover: bool = True) -> None:
        """注册全局回调：监听所有已知会话的新消息。

        Args:
            callback: 回调函数，签名 callback(msg: dict, listener)。
                msg 包含 local_id / type / sender_id / create_time /
                content / sort_seq / username（会话原始 username）字段。
            discover: 为 True 时，轮询过程中自动发现新出现的会话并注册
                回调（无需重复调用 add_all）。默认 True。

        与 add_listener 的区别：add_listener 只监听指定的单个会话，
        add_all 监听所有会话（含后续新建的群聊等）。
        """
        self._all_callback = callback
        self._discover_new = discover
        sessions = self.db.get_sessions(limit=500)
        for s in sessions:
            username = s["username"]
            if username not in self._callbacks:
                self.add_listener(username, callback)

    @property
    def watermark(self) -> Dict[str, int]:
        return dict(self._watermark)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="wxdb-listener", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        with self._workers_lock:
            queues = list(self._worker_queues.values())
            threads = list(self._worker_threads.values())
        for q in queues:
            q.put(_LISTENER_STOP)
        for t in threads:
            t.join(timeout=5)
        self.save_watermark(force=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._poll_once()
            except Exception as exc:  # 单次轮询失败不终止监听
                sys.stderr.write("listener poll error: %r\n" % exc)
            self._stop.wait(self.interval)

    def _poll_once(self) -> None:
        # 自动发现新会话（add_all 的 discover 模式）
        if getattr(self, '_discover_new', False) and getattr(self, '_all_callback', None):
            try:
                sessions = self.db.get_sessions(limit=500)
                for s in sessions:
                    username = s["username"]
                    if username not in self._callbacks:
                        self.add_listener(username, self._all_callback)
            except Exception:
                pass
        for user, callbacks in list(self._callbacks.items()):
            # 起读点 = 已确认水位 与 已分派未确认边界 的较大值：
            # 回调成功前既不推进水位，也不重复分派同一条消息
            since = max(self._watermark.get(user, 0), self._inflight.get(user, 0))
            msgs = self.db.get_new_messages(user, since_seq=since)
            if not msgs:
                continue
            last_seq = msgs[-1]["sort_seq"]
            with self._wm_lock:
                if last_seq > self._inflight.get(user, 0):
                    self._inflight[user] = last_seq
            if not callbacks:
                self._commit_watermark(user, last_seq)
                continue
            self._dispatch(user, msgs)

    def _dispatch(self, user: str, msgs: List[dict]) -> None:
        """把新消息交给该会话的工作线程处理，不阻塞轮询线程。"""
        with self._workers_lock:
            q = self._worker_queues.get(user)
            if q is None:
                q = queue.Queue()
                self._worker_queues[user] = q
                t = threading.Thread(target=self._worker_run, args=(user,),
                                     name="wxmsg-%s" % user, daemon=True)
                self._worker_threads[user] = t
                t.start()
        cbs = tuple(self._callbacks.get(user, ()))
        for m in msgs:
            m["username"] = user
            q.put((m, cbs))

    def _worker_run(self, user: str) -> None:
        q = self._worker_queues.get(user)
        if q is None:
            return
        while True:
            task = q.get()
            if task is _LISTENER_STOP:
                break
            try:
                m, cbs = task
                ok = self._run_callbacks(cbs, m)
                if not ok:
                    sys.stderr.write(
                        "listener message dropped after %d attempts: "
                        "user=%s seq=%s\n"
                        % (self.max_retries + 1, user, m.get("sort_seq"))
                    )
                # 回调成功后推进水位；重试耗尽后同样推进（已记录，避免永久阻塞）
                self._commit_watermark(user, m.get("sort_seq"))
            except Exception as exc:  # 工作线程不因单条消息异常而退出
                sys.stderr.write("listener worker error: %r\n" % exc)

    def _run_callbacks(self, cbs, m: dict) -> bool:
        """执行某条消息的全部回调；失败按 max_retries/retry_delay 重试。

        返回 True 表示回调全部成功；False 表示重试耗尽仍然失败。
        """
        for attempt in range(self.max_retries + 1):
            try:
                for cb in cbs:
                    cb(m, self)
                return True
            except Exception as exc:
                if attempt >= self.max_retries:
                    sys.stderr.write(
                        "listener callback error after %d attempts: %r\n"
                        % (attempt + 1, exc)
                    )
                    return False
                time.sleep(self.retry_delay)
        return False


def _extract_path_from_config(content: str) -> Optional[str]:
    """从配置内容中提取数据目录路径，兼容 JSON 字段 / 纯路径 / 任意文本。

    微信 4.x 不同版本配置文件格式不一：有的是纯路径，有的是 JSON
    （字段如 dataDir / fileSavePath）。这里统一兜底提取第一个 Windows 路径。
    """
    content = (content or "").strip().lstrip("\ufeff")
    if not content:
        return None
    try:
        obj = json.loads(content)
        if isinstance(obj, dict):
            for key in ("dataDir", "data_dir", "fileSavePath", "savePath",
                        "path", "defaultFileSavePath"):
                v = obj.get(key)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, str) and re.match(r"^[A-Za-z]:[\\/]", item):
                    return item
    except Exception:
        pass
    if re.match(r"^[A-Za-z]:[\\/]", content):
        return content
    m = re.search(r"[A-Za-z]:[\\/][^\s\x00-\x1f\"']+", content)
    if m:
        return m.group(0).rstrip("\\/")
    return None


def _config_candidates() -> List[str]:
    """可能的微信 4.x 配置目录（按新旧版本与 32/64 位安装差异）。"""
    out = []
    for env in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(env, "")
        if base:
            out.extend([
                os.path.join(base, "Tencent", "xwechat"),
                os.path.join(base, "Tencent", "xwechat", "config"),
                os.path.join(base, "Tencent", "WeChat"),
            ])
    return out


def _registry_data_dirs() -> List[str]:
    """从注册表读取可能指向数据目录的值（用户自定义保存位置时补充来源）。"""
    import winreg
    dirs = []
    for hive, sub in (
        (winreg.HKEY_CURRENT_USER, r"Software\Tencent\xwechat"),
        (winreg.HKEY_CURRENT_USER, r"Software\Tencent\xwechat\config"),
        (winreg.HKEY_CURRENT_USER, r"Software\Tencent\WeChat"),
    ):
        try:
            key = winreg.OpenKey(hive, sub)
        except OSError:
            continue
        try:
            i = 0
            while True:
                try:
                    name, data, _ = winreg.EnumValue(key, i)
                except OSError:
                    break
                i += 1
                if not isinstance(data, str) or not data.strip():
                    continue
                low = name.lower()
                if "path" in low or "dir" in low or "save" in low:
                    dirs.append(data.strip())
        finally:
            winreg.CloseKey(key)
    return dirs


def _locate_account_root(root: Optional[str]) -> Optional[str]:
    """在候选根目录下定位「包含账号目录」的目录。

    账号目录以含 db_storage 子目录为准（微信号不一定以 wxid_ 开头）。
    兼容两种布局：
      <root>/xwechat_files/<account>/db_storage
      <root>/<account>/db_storage
    返回的目录即 WeChatDB.db_dir（账号目录的父目录）。
    """
    if not root or not os.path.isdir(root):
        return None
    root = root.rstrip("\\/")
    candidates = [root]
    for name in ("xwechat_files", "WeChat Files", "xwechat_files_data"):
        candidates.append(os.path.join(root, name))
    seen = set()
    for cand in candidates:
        cand = cand.rstrip("\\/")
        if cand in seen or not os.path.isdir(cand):
            continue
        seen.add(cand)
        try:
            dirs = os.listdir(cand)
        except OSError:
            continue
        if any(
            os.path.isdir(os.path.join(cand, d, "db_storage"))
            for d in dirs
        ):
            return cand
    return None


def auto_detect_db_dir() -> Optional[str]:
    """自动定位微信 4.x 数据目录（不同电脑存储位置不同）。

    探测顺序：
      1. 微信配置文件（%APPDATA%/%LOCALAPPDATA%，支持 JSON/纯路径/任意文本）；
      2. 注册表；
      3. 常见默认目录（Documents / 用户主目录）。
    """
    # 1) 配置文件
    for cfg_dir in _config_candidates():
        if not os.path.isdir(cfg_dir):
            continue
        for fp in glob.glob(os.path.join(cfg_dir, "*")):
            if os.path.isdir(fp):
                continue
            try:
                with open(fp, "r", encoding="utf-8") as handle:
                    raw = handle.read(8192)
            except (UnicodeDecodeError, OSError):
                try:
                    with open(fp, "r", encoding="gbk") as handle:
                        raw = handle.read(8192)
                except (UnicodeDecodeError, OSError):
                    continue
            path = _extract_path_from_config(raw)
            if not path:
                continue
            hit = _locate_account_root(path)
            if hit:
                return hit
    # 2) 注册表
    for p in _registry_data_dirs():
        hit = _locate_account_root(p)
        if hit:
            return hit
    # 3) 常见默认目录兜底
    userprofile = os.environ.get("USERPROFILE", "")
    for base in (os.path.join(userprofile, "Documents"), userprofile):
        hit = _locate_account_root(base)
        if hit:
            return hit
    return None
