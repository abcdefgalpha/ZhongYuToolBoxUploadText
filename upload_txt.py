#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""中育云笔记文字上传器（使用官方 MDB 模板）。

与旧版的关键区别
----------------
旧版生成 legacy 的 router/header/_*.bin 文件，服务器能登记，但官方客户端打开为空。
本版改为使用下载到的官方 ``type=12`` 纯文字笔记作为模板：

    <template>/screenshot.png
    <template>/snapshot.bin
    <template>/page_mdb/data.mdb
    <template>/page_mdb/lock.mdb

生成时对每个页面：
1. 复制模板 MDB，用 ObjectBox Python SDK 修改
   ``TextInfoEntity.content``、``PageEntity.dirName``、``BlackBoardEntity.dir``，
   并同步修改 MDB 里文字图元的 ``GraphAdd.outRect``；
2. 复用模板 snapshot 的图元 ID、source 文件名和矩阵，只替换文字、局部矩形和字号；
3. 按模板截图尺寸重新生成截图；
4. 以官方客户端实际使用的 4 文件 MDB 布局上传。

访问网络的行为
--------------
默认只写本地文件，不发任何请求。只有显式传 ``--execute`` 才会访问：

    POST <base>/api/services/app/ObjectStorage/GenerateTokenV2Async
    PUT  <OSS 临时凭证返回的地址>
    POST <base>/CloudNotes/api/Resources/AddOrUpdate
    POST <base>/CloudNotes/api/Notes/AddOrUpdate

需要手动提供 Bearer token；脚本不做登录/刷新。token 不会写入任何产物。

依赖
----
    python -m pip install objectbox==5.0.0
    python -m pip install pillow        # 可选；用于把文字画进 screenshot.png

``objectbox`` 是读取/修改模板 ``data.mdb`` 的必需依赖。没有 Pillow 时截图退化为白底，
但 MDB/snapshot 仍会生成。

模板来源
--------
workspace/note91_template/native 是从 /test/91 重新下载的四个文件。
模板中的文字是 ``ciallo meow``。脚本不会修改模板目录，只修改每次生成的副本。

只支持这份模板对应的中育 ObjectBox schema（TextInfoEntity/PageEntityCommand 等
实体和属性 ID 已内置）。如需换模板，请使用同一客户端版本的 MDB。

用法（PowerShell）::

    # 仅离线生成，检查 upload_txt_out/<fileId>
    python upload_txt.py --text-file .\sample.txt --name "文字笔记" `
        --user-id 32619 --output-dir .\upload_txt_out

    # 确认后再手动联调上传
    $env:ZY_TOKEN = "<token 本身，不带 Bearer>"
    python upload_txt.py --text-file .\sample.txt --name "文字笔记" `
        --user-id 32619 --output-dir .\upload_txt_out --execute
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import struct
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
import zlib
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any, Iterable


DEFAULT_API_BASE = "http://sxz.api.zykj.org"
NOTE_ROOT_PREFIX = (
    "/storage/emulated/0/Android/data/com.friday.cloudsnote/userNote"
)
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_TEMPLATE_DIR = SCRIPT_DIR / "note91_template" / "native"

DEFAULT_RIGHT_MARGIN = 88.0
DEFAULT_BOTTOM_MARGIN = 88.0
DEFAULT_LINE_HEIGHT_RATIO = 1.34
MAX_TEXT_CHARS = 5_000_000

_ZY_KEY_TABLE = (
    ":F0wKU!Qg3}UkbW+w[:9|D3-5h=:T;7t#_GZ4#G;~ZNSq{8;}QIP>'{q.lje"
)


class UploadTxtError(RuntimeError):
    """可预期的业务、格式或网络错误。"""


# ---------------------------------------------------------------------------
# AES-128-ECB/PKCS7（与工具箱 ZyAes 一致）
# ---------------------------------------------------------------------------

def _gf_mul(a: int, b: int) -> int:
    result = 0
    for _ in range(8):
        if b & 1:
            result ^= a
        high = a & 0x80
        a = (a << 1) & 0xFF
        if high:
            a ^= 0x1B
        b >>= 1
    return result


def _gf_pow(a: int, exponent: int) -> int:
    result = 1
    base = a
    while exponent:
        if exponent & 1:
            result = _gf_mul(result, base)
        base = _gf_mul(base, base)
        exponent >>= 1
    return result


def _rotl8(value: int, shift: int) -> int:
    return ((value << shift) | (value >> (8 - shift))) & 0xFF


def _make_aes_sbox() -> tuple[int, ...]:
    sbox: list[int] = []
    for value in range(256):
        inverse = 0 if value == 0 else _gf_pow(value, 254)
        mixed = (
            inverse
            ^ _rotl8(inverse, 1)
            ^ _rotl8(inverse, 2)
            ^ _rotl8(inverse, 3)
            ^ _rotl8(inverse, 4)
            ^ 0x63
        )
        sbox.append(mixed & 0xFF)
    return tuple(sbox)


_AES_SBOX = _make_aes_sbox()


def _expand_aes128_key(key: bytes) -> list[bytes]:
    if len(key) != 16:
        raise ValueError("AES-128 key must be exactly 16 bytes")
    words = [list(key[index * 4:index * 4 + 4]) for index in range(4)]
    rcon = 1
    for index in range(4, 44):
        temp = words[index - 1].copy()
        if index % 4 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_AES_SBOX[byte] for byte in temp]
            temp[0] ^= rcon
            rcon = _gf_mul(rcon, 2)
        words.append([words[index - 4][j] ^ temp[j] for j in range(4)])
    round_keys: list[bytes] = []
    for round_index in range(11):
        round_key = bytearray()
        for word in words[round_index * 4:round_index * 4 + 4]:
            round_key.extend(word)
        round_keys.append(bytes(round_key))
    return round_keys


def _aes_add_round_key(state: bytes, round_key: bytes) -> bytes:
    return bytes(a ^ b for a, b in zip(state, round_key))


def _aes_shift_rows(state: bytes) -> bytes:
    out = bytearray(16)
    for row in range(4):
        for column in range(4):
            out[row + 4 * column] = state[row + 4 * ((column + row) % 4)]
    return bytes(out)


def _aes_mix_columns(state: bytes) -> bytes:
    out = bytearray(16)
    for column in range(4):
        offset = column * 4
        a0, a1, a2, a3 = state[offset:offset + 4]
        out[offset + 0] = _gf_mul(a0, 2) ^ _gf_mul(a1, 3) ^ a2 ^ a3
        out[offset + 1] = a0 ^ _gf_mul(a1, 2) ^ _gf_mul(a2, 3) ^ a3
        out[offset + 2] = a0 ^ a1 ^ _gf_mul(a2, 2) ^ _gf_mul(a3, 3)
        out[offset + 3] = _gf_mul(a0, 3) ^ a1 ^ a2 ^ _gf_mul(a3, 2)
    return bytes(out)


def _aes_encrypt_block(block: bytes, round_keys: list[bytes]) -> bytes:
    if len(block) != 16:
        raise ValueError("AES block must be exactly 16 bytes")
    state = _aes_add_round_key(block, round_keys[0])
    for round_index in range(1, 10):
        state = bytes(_AES_SBOX[byte] for byte in state)
        state = _aes_shift_rows(state)
        state = _aes_mix_columns(state)
        state = _aes_add_round_key(state, round_keys[round_index])
    state = bytes(_AES_SBOX[byte] for byte in state)
    state = _aes_shift_rows(state)
    state = _aes_add_round_key(state, round_keys[10])
    return state


def aes_ecb_pkcs7_base64(plaintext: str, key: str) -> str:
    key_bytes = key.encode("utf-8")
    if len(key_bytes) != 16:
        raise ValueError("AES-128 key must be exactly 16 UTF-8 bytes")
    data = plaintext.encode("utf-8")
    padding = 16 - (len(data) % 16)
    data += bytes([padding]) * padding
    round_keys = _expand_aes128_key(key_bytes)
    encrypted = bytearray()
    for offset in range(0, len(data), 16):
        encrypted.extend(_aes_encrypt_block(data[offset:offset + 16], round_keys))
    return base64.b64encode(bytes(encrypted)).decode("ascii")


def zy_aes_key_for(day: date) -> str:
    year, month, day_of_month = day.year, day.month, day.day
    mixed = 33 + day_of_month * month * 33
    head = chr((mixed % 94) + 33)
    tail_index = day_of_month + month
    tail = (
        _ZY_KEY_TABLE[tail_index]
        if tail_index < len(_ZY_KEY_TABLE)
        else _ZY_KEY_TABLE[-1]
    )
    offset = (year * month * day_of_month) % len(_ZY_KEY_TABLE)
    rotated = _ZY_KEY_TABLE[offset:] + _ZY_KEY_TABLE[:offset]
    return f"{head}{rotated[:14]}{tail}"


def _md5_upper(data: bytes) -> str:
    return hashlib.md5(data).hexdigest().upper()


# ---------------------------------------------------------------------------
# 文本折行
# ---------------------------------------------------------------------------

def _is_wide_char(char: str) -> bool:
    if char.isspace():
        return False
    if unicodedata.east_asian_width(char) in ("W", "F"):
        return True
    return ord(char) >= 0x1F300


def _char_width(char: str, font_size: float) -> float:
    if char.isspace():
        return font_size * 0.33
    width = unicodedata.east_asian_width(char)
    if width in ("W", "F"):
        return font_size
    if ord(char) < 128:
        if char.isalnum():
            return font_size * 0.58
        return font_size * 0.42
    if width == "A":
        return font_size * 0.65
    return font_size * 0.68


def _text_width(text: str, font_size: float) -> float:
    return sum(_char_width(char, font_size) for char in text)


def _text_units(paragraph: str) -> Iterable[str]:
    index = 0
    length = len(paragraph)
    while index < length:
        char = paragraph[index]
        if char.isspace():
            end = index + 1
            while end < length and paragraph[end].isspace():
                end += 1
            yield paragraph[index:end]
            index = end
        elif _is_wide_char(char):
            yield char
            index += 1
        else:
            end = index + 1
            while (
                end < length
                and not paragraph[end].isspace()
                and not _is_wide_char(paragraph[end])
            ):
                end += 1
            yield paragraph[index:end]
            index = end


def _wrap_paragraph(paragraph: str, max_width: float, font_size: float) -> list[str]:
    if paragraph == "":
        return [""]
    lines: list[str] = []
    current = ""
    for unit in _text_units(paragraph):
        if not current and unit.isspace():
            continue
        candidate = current + unit
        if _text_width(candidate, font_size) <= max_width:
            current = candidate
            continue
        if current.strip():
            lines.append(current.rstrip())
        current = ""
        if unit.isspace():
            continue
        if _text_width(unit, font_size) <= max_width:
            current = unit
            continue
        for char in unit:
            candidate = current + char
            if current and _text_width(candidate, font_size) > max_width:
                lines.append(current.rstrip())
                current = ""
            current += char
    if current.strip() or not lines:
        lines.append(current.rstrip())
    return lines


def wrap_text(
    text: str,
    *,
    box_width: float,
    box_height: float,
    font_size: float,
    line_height: float,
) -> list[list[str]]:
    """把文字折行并分页；不把页面标签或页码写进内容。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\x00" in normalized:
        raise UploadTxtError("文字中包含 NUL 字符，无法写入原生文本")
    normalized = normalized.expandtabs(4)
    max_width = max(40.0, box_width * 0.95)

    lines: list[str] = []
    for paragraph in normalized.split("\n"):
        lines.extend(_wrap_paragraph(paragraph, max_width, font_size))
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        raise UploadTxtError("文字内容为空")

    lines_per_page = max(
        1,
        int((box_height - font_size) // max(1.0, line_height)) + 1,
    )
    pages: list[list[str]] = []
    for start in range(0, len(lines), lines_per_page):
        chunk = lines[start:start + lines_per_page]
        if not any(line for line in chunk):
            chunk = [" "]
        pages.append(chunk)
    return pages


# ---------------------------------------------------------------------------
# Protobuf 基础 parser/serializer（用于 snapshot 和 GraphData）
# ---------------------------------------------------------------------------

def _read_varint(data: bytes, position: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        if position >= len(data):
            raise UploadTxtError("Protobuf varint 截断")
        byte = data[position]
        position += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, position
        shift += 7
        if shift >= 70:
            raise UploadTxtError("Protobuf varint 过长")


def _pb_fields(data: bytes) -> list[tuple[int, int, Any]]:
    fields: list[tuple[int, int, Any]] = []
    position = 0
    while position < len(data):
        key, position = _read_varint(data, position)
        number, wire = key >> 3, key & 7
        if number <= 0:
            raise UploadTxtError("Protobuf 字段号无效")
        if wire == 0:
            value, position = _read_varint(data, position)
            fields.append((number, wire, value))
        elif wire == 1:
            if position + 8 > len(data):
                raise UploadTxtError("Protobuf fixed64 截断")
            fields.append((number, wire, data[position:position + 8]))
            position += 8
        elif wire == 2:
            length, position = _read_varint(data, position)
            if length < 0 or position + length > len(data):
                raise UploadTxtError("Protobuf length-delimited 截断")
            fields.append((number, wire, data[position:position + length]))
            position += length
        elif wire == 5:
            if position + 4 > len(data):
                raise UploadTxtError("Protobuf fixed32 截断")
            fields.append((number, wire, data[position:position + 4]))
            position += 4
        else:
            raise UploadTxtError(f"不支持的 Protobuf wire type {wire}")
    return fields


def _pb_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _pb_encode(fields: Iterable[tuple[int, int, Any]]) -> bytes:
    out = bytearray()
    for number, wire, value in fields:
        out.extend(_pb_varint((number << 3) | wire))
        if wire == 0:
            out.extend(_pb_varint(int(value)))
        elif wire == 1:
            out.extend(bytes(value))
        elif wire == 2:
            raw = bytes(value)
            out.extend(_pb_varint(len(raw)))
            out.extend(raw)
        elif wire == 5:
            out.extend(bytes(value))
        else:
            raise UploadTxtError(f"无法编码 Protobuf wire type {wire}")
    return bytes(out)


def _pb_all(fields: list[tuple[int, int, Any]], number: int) -> list[Any]:
    return [value for field, _, value in fields if field == number]


def _pb_first(fields: list[tuple[int, int, Any]], number: int, default: Any = None) -> Any:
    values = _pb_all(fields, number)
    return values[0] if values else default


def _pb_int(fields: list[tuple[int, int, Any]], number: int, default: int = 0) -> int:
    value = _pb_first(fields, number, default)
    return int(value) if isinstance(value, int) else default


def _pb_float(fields: list[tuple[int, int, Any]], number: int, default: float = 0.0) -> float:
    value = _pb_first(fields, number)
    if value is None:
        return default
    return struct.unpack("<f", bytes(value))[0]


def _pb_string(fields: list[tuple[int, int, Any]], number: int, default: str = "") -> str:
    value = _pb_first(fields, number)
    if value is None:
        return default
    return bytes(value).decode("utf-8", errors="strict")


def _pb_rect(left: float, top: float, right: float, bottom: float) -> bytes:
    return _pb_encode(
        [
            (1, 5, struct.pack("<f", left)),
            (2, 5, struct.pack("<f", top)),
            (3, 5, struct.pack("<f", right)),
            (4, 5, struct.pack("<f", bottom)),
        ]
    )


def _pb_replace(
    fields: list[tuple[int, int, Any]],
    number: int,
    value: Any,
    wire: int = 2,
) -> list[tuple[int, int, Any]]:
    out: list[tuple[int, int, Any]] = []
    replaced = False
    for field, field_wire, field_value in fields:
        if field == number:
            if not replaced:
                out.append((number, wire, value))
                replaced = True
        else:
            out.append((field, field_wire, field_value))
    if not replaced:
        out.append((number, wire, value))
    return out


def _signed32(value: int) -> int:
    value &= 0xFFFFFFFF
    return value - 0x100000000 if value & 0x80000000 else value


def _argb_to_rgb(value: int) -> tuple[int, int, int]:
    value &= 0xFFFFFFFF
    return ((value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF)


def _png_size(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise UploadTxtError("模板 screenshot.png 不是合法 PNG")
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        raise UploadTxtError("模板 screenshot.png 尺寸无效")
    return width, height


# ---------------------------------------------------------------------------
# 模板读取与 snapshot 变换
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TemplateInfo:
    root: Path
    page_width: int
    page_height: int
    trans_x: float
    trans_y: float
    text_graph_id: str
    root_graph_id: str
    source_file_name: str
    color_argb: int
    default_font_size: float
    snapshot: bytes
    mdb_dir: Path


def _template_info(root: Path) -> TemplateInfo:
    snapshot_file = root / "snapshot.bin"
    screenshot_file = root / "screenshot.png"
    mdb_dir = root / "page_mdb"
    for required in (
        snapshot_file,
        screenshot_file,
        mdb_dir / "data.mdb",
        mdb_dir / "lock.mdb",
    ):
        if not required.is_file():
            raise UploadTxtError(f"模板缺少文件：{required}")
    snapshot = snapshot_file.read_bytes()
    screenshot = screenshot_file.read_bytes()
    page_width, page_height = _png_size(screenshot)

    top = _pb_fields(snapshot)
    graph_raw = _pb_first(top, 2)
    if graph_raw is None:
        raise UploadTxtError("模板 snapshot 缺少 graphSnapshot")
    root_graph = _pb_fields(bytes(graph_raw))
    text_nodes: list[list[tuple[int, int, Any]]] = []
    for child_raw in _pb_all(root_graph, 5):
        child = _pb_fields(bytes(child_raw))
        if _pb_int(child, 2) == 5:
            text_nodes.append(child)
    if len(text_nodes) != 1:
        raise UploadTxtError("模板必须恰好包含一个文字图元")
    text = text_nodes[0]
    graph_id = _pb_string(text, 1)
    source_file_name = _pb_string(text, 6)
    if not graph_id or not source_file_name:
        raise UploadTxtError("模板文字图元缺少 id 或 sourceFileName")

    matrix_raw = _pb_first(text, 4)
    if matrix_raw is None:
        trans_x = trans_y = 0.0
    else:
        matrix = _pb_fields(bytes(matrix_raw))
        trans_x = _pb_float(matrix, 4)
        trans_y = _pb_float(matrix, 7)

    paint_raw = _pb_first(text, 9)
    color_argb = 0xFF000000
    default_font_size = 36.0
    if paint_raw is not None:
        paint = _pb_fields(bytes(paint_raw))
        color_value = _pb_int(paint, 2, color_argb)
        if color_value:
            color_argb = _signed32(color_value)
        default_font_size = _pb_float(paint, 6, default_font_size)

    root_id = _pb_string(root_graph, 1)
    return TemplateInfo(
        root=root,
        page_width=page_width,
        page_height=page_height,
        trans_x=trans_x,
        trans_y=trans_y,
        text_graph_id=graph_id,
        root_graph_id=root_id,
        source_file_name=source_file_name,
        color_argb=color_argb,
        default_font_size=default_font_size,
        snapshot=snapshot,
        mdb_dir=mdb_dir,
    )


def _snapshot_for_page(
    template: TemplateInfo,
    *,
    content: str,
    box_width: float,
    box_height: float,
    font_size: float,
) -> bytes:
    top = _pb_fields(template.snapshot)
    graph_raw = _pb_first(top, 2)
    if graph_raw is None:
        raise UploadTxtError("模板 snapshot 缺少 graphSnapshot")
    root = _pb_fields(bytes(graph_raw))

    new_children: list[bytes] = []
    text_count = 0
    for child_raw in _pb_all(root, 5):
        child = _pb_fields(bytes(child_raw))
        if _pb_int(child, 2) != 5:
            new_children.append(bytes(child_raw))
            continue
        paint_raw = _pb_first(child, 9)
        if paint_raw is None:
            paint = [
                (2, 0, 0xFF000000),
                (6, 5, struct.pack("<f", font_size)),
            ]
        else:
            paint = _pb_fields(bytes(paint_raw))
            paint = _pb_replace(
                paint, 6, struct.pack("<f", font_size), 5
            )
        child = _pb_replace(
            child, 3, _pb_rect(0.0, 0.0, box_width, box_height)
        )
        child = _pb_replace(child, 9, _pb_encode(paint))
        child = _pb_replace(
            child, 10, content.encode("utf-8")
        )
        new_children.append(_pb_encode(child))
        text_count += 1
    if text_count != 1:
        raise UploadTxtError("模板必须恰好包含一个文字图元")

    rebuilt_root: list[tuple[int, int, Any]] = []
    inserted = False
    for field, wire, value in root:
        if field == 5:
            if not inserted:
                rebuilt_root.extend((5, 2, child) for child in new_children)
                inserted = True
            continue
        rebuilt_root.append((field, wire, value))
    if not inserted:
        rebuilt_root.extend((5, 2, child) for child in new_children)

    return _pb_encode(_pb_replace(top, 2, _pb_encode(rebuilt_root)))


def _graph_data_out_rect(data: bytes, width: float, height: float) -> bytes:
    fields = _pb_fields(data)
    fields = _pb_replace(fields, 3, _pb_rect(0.0, 0.0, width, height))
    return _pb_encode(fields)


def _graph_data_id(data: bytes) -> str:
    fields = _pb_fields(data)
    value = _pb_first(fields, 2)
    if value is None:
        return ""
    return bytes(value).decode("utf-8", errors="strict")


# ---------------------------------------------------------------------------
# 截图
# ---------------------------------------------------------------------------

def _white_png(width: int, height: int) -> bytes:
    raw = b"".join(
        b"\x00" + (b"\xff\xff\xff" * width)
        for _ in range(height)
    )

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def _find_screenshot_font(font_size: int) -> Any | None:
    try:
        from PIL import ImageFont
    except ImportError:
        return None
    candidates = [
        os.environ.get("UPLOAD_TXT_FONT"),
        str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "msyh.ttc"),
        str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "simsun.ttc"),
        str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "simhei.ttf"),
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/System/Library/Fonts/PingFang.ttc",
        str(
            SCRIPT_DIR.parent
            / "ZhongYuToolBox_Next_Modify"
            / "assets"
            / "fonts"
            / "board"
            / "NotoSansSC.ttf"
        ),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        try:
            if Path(candidate).is_file():
                return ImageFont.truetype(candidate, font_size)
        except Exception:
            continue
    return None


def _screenshot_bytes(
    *,
    width: int,
    height: int,
    lines: list[str],
    trans_x: float,
    trans_y: float,
    font_size: float,
    line_height: float,
    color_argb: int,
    font_path: str | None,
) -> bytes:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return _white_png(width, height)

    image = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    font = None
    if font_path:
        try:
            font = ImageFont.truetype(font_path, int(round(font_size)))
        except Exception:
            font = None
    if font is None:
        font = _find_screenshot_font(int(round(font_size)))
    if font is None:
        try:
            font = ImageFont.load_default()
        except Exception:
            font = None
    color = _argb_to_rgb(color_argb)
    try:
        for index, line in enumerate(lines):
            if not line:
                continue
            if font is None:
                raise RuntimeError("没有可用字体")
            draw.text(
                (trans_x, trans_y + index * line_height),
                line,
                font=font,
                fill=color,
            )
    except Exception:
        image = Image.new("RGB", (width, height), (255, 255, 255))
    from io import BytesIO

    buffer = BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# 用 ObjectBox Python SDK 修改 MDB 模板
# ---------------------------------------------------------------------------

_OBX_CACHE: dict[str, Any] | None = None


def _objectbox_schema() -> dict[str, Any]:
    global _OBX_CACHE
    if _OBX_CACHE is not None:
        return _OBX_CACHE
    try:
        from objectbox import Store
        from objectbox.model.entity import Entity
        from objectbox.model.iduid import IdUid
        from objectbox.model.properties import (
            Bool,
            Bytes,
            Float32,
            Id,
            Int32,
            Int64,
            Relation,
            String as ObxString,
        )
    except ImportError as error:
        raise UploadTxtError(
            "缺少 objectbox 模块；请先运行 "
            "`python -m pip install objectbox==5.0.0`"
        ) from error

    class TextInfoEntity:
        id = Id(uid=7568483579341312750)
        width = Float32(uid=384227753751344089)
        color = Int32(uid=5193906340737883215)
        textSize = Float32(uid=2430925709763338506)
        style = Int32(uid=5285358854095939391)
        content = ObxString(uid=5784995765710474993)
        recordId = Relation("TextRecordEntity", uid=5422326425890266339)

    class PageEntity:
        id = Id(uid=4158900098315997984)
        dirName = ObxString(uid=8144911141438072323)
        isChange = Bool(uid=8953445388604105523)
        commandFileName = ObxString(uid=5799487931391644931)
        commandIndex = Int32(uid=3846866282671597737)
        blackBoardEntityId = Relation(
            "BlackBoardEntity", uid=6370233532038825797
        )
        recordEntityId = Relation("RecordEntity", uid=6561183928856383072)
        headerEntityId = Relation("HeaderEntity", uid=7278221643870379970)

    class BlackBoardEntity:
        id = Id(uid=2829339404269053744)
        dir = ObxString(uid=186877666806702259)

    class CommandInfoEntity:
        id = Id(uid=6108579328042481490)
        delayTime = Int64(uid=7495600893346042381)
        duration = Int64(uid=2920998592584590400)
        isPlay = Bool(uid=5866029188196944840)
        commandEnum = Int32(uid=2864037025762273844)
        data = Bytes(uid=7102134513203239881)
        recordId = Relation(
            "CommandRecordEntity", uid=1129747418098677705
        )

    def bind(entity: Any, entity_id: int, specs: dict[str, tuple], last: tuple) -> Any:
        entity._iduid = IdUid(entity_id, entity._uid)
        for prop in entity._properties:
            spec = specs[prop.name]
            prop_id, prop_uid = spec[0], spec[1]
            prop.iduid = IdUid(prop_id, prop_uid)
            if prop.index is not None and len(spec) > 2 and spec[2] is not None:
                prop.index.iduid = IdUid(*spec[2])
        entity._last_property_iduid = IdUid(*last)
        entity._on_sync()
        return entity

    text_info = Entity(uid=3085609912032192157, python_names=True)(TextInfoEntity)
    bind(
        text_info,
        11,
        {
            "id": (1, 7568483579341312750),
            "width": (2, 384227753751344089),
            "color": (3, 5193906340737883215),
            "textSize": (4, 2430925709763338506),
            "style": (5, 5285358854095939391),
            "content": (6, 5784995765710474993),
            "recordId": (7, 5422326425890266339, (11, 3424803898414461454)),
        },
        (7, 5422326425890266339),
    )

    page = Entity(uid=3184073876524851644, python_names=True)(PageEntity)
    bind(
        page,
        14,
        {
            "id": (1, 4158900098315997984),
            "dirName": (2, 8144911141438072323),
            "isChange": (3, 8953445388604105523),
            "commandFileName": (4, 5799487931391644931),
            "commandIndex": (5, 3846866282671597737),
            "blackBoardEntityId": (
                6,
                6370233532038825797,
                (15, 2192016506092991606),
            ),
            "recordEntityId": (
                7,
                6561183928856379970,
                (16, 5117758800188434743),
            ),
            "headerEntityId": (
                8,
                7278221643870379970,
                (17, 5180167903368983391),
            ),
        },
        (8, 7278221643870379970),
    )

    blackboard = Entity(uid=7195762691495625457, python_names=True)(
        BlackBoardEntity
    )
    bind(
        blackboard,
        12,
        {
            "id": (1, 2829339404269053744),
            "dir": (2, 186877666806702259),
        },
        (2, 186877666806702259),
    )

    command_info = Entity(uid=7743195144794219448, python_names=True)(
        CommandInfoEntity
    )
    bind(
        command_info,
        5,
        {
            "id": (1, 6108579328042481490),
            "delayTime": (2, 7495600893346042381),
            "duration": (3, 2920998592584590400),
            "isPlay": (4, 5866029188196944840),
            "commandEnum": (5, 2864037025762273844),
            "data": (6, 7102134513203239881),
            "recordId": (
                7,
                1129747418098677705,
                (5, 6471342414470418154),
            ),
        },
        (7, 1129747418098677705),
    )

    _OBX_CACHE = {
        "Store": Store,
        "TextInfoEntity": text_info,
        "PageEntity": page,
        "BlackBoardEntity": blackboard,
        "CommandInfoEntity": command_info,
    }
    return _OBX_CACHE


def _patch_page_mdb(
    template: TemplateInfo,
    *,
    content: str,
    font_size: float,
    page_id: str,
    version_id: str,
    file_id: str,
    user_id: str,
    box_width: float,
    box_height: float,
) -> tuple[bytes, bytes]:
    schema = _objectbox_schema()
    Store = schema["Store"]
    with tempfile.TemporaryDirectory(prefix="upload_txt_mdb_") as temp:
        db_dir = Path(temp) / "page_mdb"
        shutil.copytree(template.mdb_dir, db_dir)
        store = Store(
            directory=str(db_dir),
            model=None,
            skip_model_sync=True,
        )
        try:
            text_box = store.box(schema["TextInfoEntity"])
            page_box = store.box(schema["PageEntity"])
            blackboard_box = store.box(schema["BlackBoardEntity"])
            command_box = store.box(schema["CommandInfoEntity"])

            text_rows = text_box.get_all()
            pages = page_box.get_all()
            if len(text_rows) != 1:
                raise UploadTxtError("模板 MDB 中应当恰好有 1 个 TextInfoEntity")
            if len(pages) != 1:
                raise UploadTxtError("模板 MDB 中应当恰好有 1 个 PageEntity")
            text_info = text_rows[0]
            page = pages[0]

            blackboard_id = page.blackBoardEntityId
            blackboard = blackboard_box.get(blackboard_id)
            if blackboard is None:
                raise UploadTxtError("模板 MDB 中找不到 PageEntity 的 BlackBoard")

            new_blackboard_dir = (
                f"{NOTE_ROOT_PREFIX}/{user_id}/note/{file_id}/{version_id}"
            )

            text_info.content = content
            text_info.textSize = float(font_size)
            page.dirName = page_id
            page.isChange = False
            blackboard.dir = new_blackboard_dir

            matching_commands = []
            for command in command_box.get_all():
                if command.commandEnum != 1:
                    continue
                if command.recordId != page.recordEntityId:
                    continue
                if _graph_data_id(command.data) != template.text_graph_id:
                    continue
                command.data = _graph_data_out_rect(
                    command.data, box_width, box_height
                )
                matching_commands.append(command)
            if not matching_commands:
                raise UploadTxtError(
                    "模板 MDB 中找不到与文字图元对应的 GraphAdd 命令"
                )

            with store.write_tx():
                text_box.put(text_info)
                page_box.put(page)
                blackboard_box.put(blackboard)
                for command in matching_commands:
                    command_box.put(command)
        finally:
            store.close()
        data_bytes = (db_dir / "data.mdb").read_bytes()
        lock_bytes = (db_dir / "lock.mdb").read_bytes()
        return data_bytes, lock_bytes


# ---------------------------------------------------------------------------
# 笔记计划与本地文件
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GeneratedFile:
    page_index: int
    version_id: str
    page_id: str
    local_relative: str
    remote_relative: str
    data: bytes
    resource_type: int


@dataclass(frozen=True)
class GeneratedPage:
    page_index: int
    version_id: str
    page_id: str
    line_count: int
    text_length: int


@dataclass(frozen=True)
class NotePlan:
    file_id: str
    name: str
    user_id: str
    parent_id: str
    logical_note_root: str
    pages: tuple[GeneratedPage, ...]
    files: tuple[GeneratedFile, ...]
    created_at: str
    template_dir: str


def _generate_file_id() -> str:
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    return "h" + "".join(secrets.choice(alphabet) for _ in range(32))


def _validate_file_id(file_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", file_id):
        raise UploadTxtError("fileId 只能是 1-64 位字母、数字、下划线或连字符")


def _validate_user_id(user_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", user_id):
        raise UploadTxtError("userId 看起来不合法")


def _timestamp_string(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _logical_note_root(user_id: str, file_id: str) -> str:
    return f"{NOTE_ROOT_PREFIX}/{user_id}/note/{file_id}"


def _build_plan(
    *,
    args: argparse.Namespace,
    text: str,
    template: TemplateInfo,
    file_id: str,
    user_id: str,
    version_base: int,
    timestamp: datetime,
) -> NotePlan:
    font_size = float(args.font_size or template.default_font_size)
    line_height = font_size * float(args.line_height_ratio)
    right_margin = float(args.margin_right)
    bottom_margin = float(args.margin_bottom)
    box_width = template.page_width - template.trans_x - right_margin
    box_height = template.page_height - template.trans_y - bottom_margin
    if box_width < 80 or box_height < 80:
        raise UploadTxtError(
            "模板页面剩余文字区域过小，请检查边距或模板尺寸"
        )

    chunks = wrap_text(
        text,
        box_width=box_width,
        box_height=box_height,
        font_size=font_size,
        line_height=line_height,
    )
    pages: list[GeneratedPage] = []
    files: list[GeneratedFile] = []
    for page_index, chunk in enumerate(chunks):
        version_id = str(version_base + page_index)
        page_id = str(uuid.uuid4())
        page_text = "\n".join(chunk)
        mdb_data, lock_data = _patch_page_mdb(
            template,
            content=page_text,
            font_size=font_size,
            page_id=page_id,
            version_id=version_id,
            file_id=file_id,
            user_id=user_id,
            box_width=box_width,
            box_height=box_height,
        )
        snapshot = _snapshot_for_page(
            template,
            content=page_text,
            box_width=box_width,
            box_height=box_height,
            font_size=font_size,
        )
        screenshot = _screenshot_bytes(
            width=template.page_width,
            height=template.page_height,
            lines=chunk,
            trans_x=template.trans_x,
            trans_y=template.trans_y,
            font_size=font_size,
            line_height=line_height,
            color_argb=template.color_argb,
            font_path=args.screenshot_font,
        )
        pages.append(
            GeneratedPage(
                page_index=page_index,
                version_id=version_id,
                page_id=page_id,
                line_count=len(chunk),
                text_length=len(page_text),
            )
        )
        files.extend(
            [
                GeneratedFile(
                    page_index=page_index,
                    version_id=version_id,
                    page_id=page_id,
                    local_relative=f"{page_id}/screenshot.png",
                    remote_relative="screenshot.png",
                    data=screenshot,
                    resource_type=2,
                ),
                GeneratedFile(
                    page_index=page_index,
                    version_id=version_id,
                    page_id=page_id,
                    local_relative=f"{page_id}/snapshot.bin",
                    remote_relative="snapshot.bin",
                    data=snapshot,
                    resource_type=1,
                ),
                GeneratedFile(
                    page_index=page_index,
                    version_id=version_id,
                    page_id=page_id,
                    local_relative="page_mdb/data.mdb",
                    remote_relative="data.mdb",
                    data=mdb_data,
                    resource_type=1,
                ),
                GeneratedFile(
                    page_index=page_index,
                    version_id=version_id,
                    page_id=page_id,
                    local_relative="page_mdb/lock.mdb",
                    remote_relative="lock.mdb",
                    data=lock_data,
                    resource_type=1,
                ),
            ]
        )

    return NotePlan(
        file_id=file_id,
        name=args.name,
        user_id=user_id,
        parent_id=args.parent_id,
        logical_note_root=_logical_note_root(user_id, file_id),
        pages=tuple(pages),
        files=tuple(files),
        created_at=_timestamp_string(timestamp),
        template_dir=str(template.root),
    )


def _resource_plan(plan: NotePlan) -> list[dict[str, Any]]:
    resources: list[dict[str, Any]] = []
    for generated in plan.files:
        resources.append(
            {
                "relative": (
                    f"{generated.version_id}/{generated.local_relative}"
                ),
                "remoteRelative": (
                    f"{generated.version_id}/{generated.remote_relative}"
                ),
                "id": (
                    f"{plan.logical_note_root}/{generated.version_id}/"
                    f"{generated.local_relative}"
                ),
                "fileId": plan.file_id,
                "pageName": (
                    f"{plan.logical_note_root}/{generated.version_id}"
                ),
                "pageIndex": generated.page_index,
                "md5": _md5_upper(generated.data),
                "resourceType": generated.resource_type,
                "size": len(generated.data),
            }
        )
    return resources


def _manifest_document(plan: NotePlan, args: argparse.Namespace) -> dict[str, Any]:
    return {
        "format": "native-mdb-template-v1",
        "generator": "workspace/upload_txt.py",
        "createdAt": plan.created_at,
        "fileId": plan.file_id,
        "fileName": plan.name,
        "userId": plan.user_id,
        "parentId": plan.parent_id,
        "logicalNoteRoot": plan.logical_note_root,
        "templateDir": plan.template_dir,
        "pages": [
            {
                "versionId": page.version_id,
                "pageId": page.page_id,
                "pageIndex": page.page_index,
                "lineCount": page.line_count,
                "textLength": page.text_length,
            }
            for page in plan.pages
        ],
        "resources": _resource_plan(plan),
        "noteRecord": {
            "fileId": plan.file_id,
            "fileName": plan.name,
            "parentId": plan.parent_id,
            "type": 12,
        },
        "api": {
            "baseUrl": args.base_url,
            "saveResources": "POST /CloudNotes/api/Resources/AddOrUpdate",
            "saveNote": "POST /CloudNotes/api/Notes/AddOrUpdate",
        },
    }


def _write_note_tree(plan: NotePlan, output_dir: Path) -> Path:
    _validate_file_id(plan.file_id)
    output_dir = output_dir.resolve()
    note_dir = (output_dir / plan.file_id).resolve()
    if output_dir != note_dir and output_dir not in note_dir.parents:
        raise UploadTxtError("目标路径不在输出目录内")
    if note_dir.exists():
        raise UploadTxtError(
            f"笔记目录已存在：{note_dir}；如需覆盖请显式加 --overwrite"
        )

    note_dir.mkdir(parents=True, exist_ok=False)
    for generated in plan.files:
        target = note_dir / generated.version_id / generated.local_relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(generated.data)

    (note_dir / ".cloud_note_resource_index.json").write_text(
        json.dumps(
            {
                "fileId": plan.file_id,
                "pages": [
                    {
                        "versionId": page.version_id,
                        "pageIndex": page.page_index,
                    }
                    for page in plan.pages
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return note_dir


def _write_manifest(
    note_dir: Path,
    plan: NotePlan,
    args: argparse.Namespace,
) -> None:
    (note_dir / ".upload_txt_manifest.json").write_text(
        json.dumps(_manifest_document(plan, args), ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 网络：只有 --execute 才会进入
# ---------------------------------------------------------------------------

class _Network:
    def __init__(self, timeout: float) -> None:
        self.timeout = timeout

    def request(
        self,
        url: str,
        *,
        method: str,
        data: bytes | None,
        headers: dict[str, str],
    ) -> tuple[int, dict[str, str], bytes]:
        request = urllib.request.Request(
            url,
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return (
                    getattr(response, "status", response.getcode()),
                    dict(response.headers.items()),
                    response.read(),
                )
        except urllib.error.HTTPError as error:
            body = error.read()
            detail = body[:800].decode("utf-8", errors="replace")
            raise UploadTxtError(
                f"HTTP {error.code}：{method} {url}\n{detail}"
            ) from None
        except urllib.error.URLError as error:
            raise UploadTxtError(
                f"网络错误：{method} {url}：{error.reason}"
            ) from None
        except TimeoutError as error:
            raise UploadTxtError(f"请求超时：{method} {url}：{error}") from None

    def post_json(
        self,
        url: str,
        payload: Any,
        *,
        token: str,
        timeout: float,
    ) -> dict[str, Any]:
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        status, _, raw = self.request(
            url,
            method="POST",
            data=body,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        if not 200 <= status < 300:
            raise UploadTxtError(f"接口返回 HTTP {status}：{url}")
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except Exception as error:
            raise UploadTxtError(f"接口返回不是 JSON：{url}：{error}") from None
        if not isinstance(decoded, dict):
            raise UploadTxtError(f"接口返回结构异常：{url}")
        return decoded


def _ensure_api_ok(decoded: dict[str, Any], message: str) -> None:
    code = decoded.get("code")
    if code is not None:
        try:
            is_zero = int(code) == 0
        except Exception:
            is_zero = str(code) == "0"
        if not is_zero:
            raise UploadTxtError(f"{message}：{decoded.get('msg') or code}")
    if decoded.get("success") is False:
        error = decoded.get("error") or decoded.get("message") or "未知错误"
        raise UploadTxtError(f"{message}：{error}")


def _post_encrypted_json(
    *,
    network: _Network,
    base_url: str,
    path: str,
    payload: Any,
    token: str,
    timeout: float,
    aes_key: str,
) -> dict[str, Any]:
    plaintext = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    )
    cipher = aes_ecb_pkcs7_base64(plaintext, aes_key)
    status, _, raw = network.request(
        base_url.rstrip("/") + path,
        method="POST",
        data=cipher.encode("ascii"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    if not 200 <= status < 300:
        raise UploadTxtError(f"接口返回 HTTP {status}：{path}")
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except Exception as error:
        raise UploadTxtError(f"接口返回不是 JSON：{path}：{error}") from None
    if not isinstance(decoded, dict):
        raise UploadTxtError(f"接口返回结构异常：{path}")
    _ensure_api_ok(decoded, "接口调用失败")
    return decoded


def _generate_sts_token(
    *,
    network: _Network,
    base_url: str,
    token: str,
    user_id: str,
    nonce: str,
    timeout: float,
) -> dict[str, Any]:
    ts = int(time.time() * 1000)
    sign = _md5_upper(
        f"{user_id}+note_v2+res+2++0+{nonce}+{ts}".encode("utf-8")
    )
    decoded = network.post_json(
        base_url.rstrip("/")
        + "/api/services/app/ObjectStorage/GenerateTokenV2Async",
        {
            "fc": 1,
            "fr": 1,
            "ft": 2,
            "fe": "",
            "fo": "0",
            "nonce": nonce,
            "ts": ts,
            "sign": sign,
        },
        token=token,
        timeout=timeout,
    )
    if decoded.get("success") is False:
        error = decoded.get("error") or decoded.get("message") or "未知错误"
        raise UploadTxtError(f"获取 OSS 临时凭证失败：{error}")
    result = decoded.get("result")
    if not isinstance(result, dict):
        raise UploadTxtError("获取 OSS 临时凭证失败：缺少 result")
    return result


def _upload_to_oss(
    *,
    network: _Network,
    base_url: str,
    token: str,
    user_id: str,
    file_id: str,
    remote_file_name: str,
    data: bytes,
    mime: str,
    timeout: float,
) -> str:
    credential = _generate_sts_token(
        network=network,
        base_url=base_url,
        token=token,
        user_id=user_id,
        nonce=file_id,
        timeout=timeout,
    )
    access_key_id = str(credential["accessKeyId"])
    access_key_secret = str(credential["accessKeySecret"])
    security_token = str(credential["securityToken"])
    bucket = str(credential.get("bucket") or "")
    endpoint = str(credential.get("endpoint") or "")
    region = str(credential.get("region") or "oss-cn-hangzhou")

    if not endpoint:
        endpoint = f"https://{bucket}.{region}.aliyuncs.com"
    endpoint = endpoint.rstrip("/")
    if not bucket:
        if "//" in endpoint:
            bucket = endpoint.split("//", 1)[1].split(".", 1)[0]
        else:
            bucket = "ezy-sxz"

    date_folder = datetime.now().strftime("%Y%m%d")
    remote_file = f"note_v2/res/{user_id}/{date_folder}/{file_id}/{remote_file_name}"
    url = f"{endpoint}/{remote_file}"

    date_header = format_datetime(datetime.now(timezone.utc), usegmt=True)
    canonical = "\n".join(
        [
            "PUT",
            "",
            mime,
            date_header,
            f"x-oss-security-token:{security_token}",
            f"/{bucket}/{remote_file}",
        ]
    )
    signature = base64.b64encode(
        hmac.new(
            access_key_secret.encode("utf-8"),
            canonical.encode("utf-8"),
            hashlib.sha1,
        ).digest()
    ).decode("ascii")

    status, _, response_body = network.request(
        url,
        method="PUT",
        data=data,
        headers={
            "Date": date_header,
            "Content-Type": mime,
            "Content-Length": str(len(data)),
            "x-oss-security-token": security_token,
            "Authorization": f"OSS {access_key_id}:{signature}",
        },
    )
    if not 200 <= status < 300:
        detail = response_body[:500].decode("utf-8", errors="replace")
        raise UploadTxtError(f"OSS 上传失败 HTTP {status}：{detail}")
    return url


def _mime_type(remote_relative: str) -> str:
    lower = remote_relative.lower()
    if lower.endswith(".png"):
        return "image/png"
    return "application/octet-stream"


def _upload_plan(
    *,
    plan: NotePlan,
    args: argparse.Namespace,
    network: _Network,
) -> dict[str, Any]:
    token = args.token
    if not token:
        raise UploadTxtError("缺少 token")
    if not args.user_id:
        raise UploadTxtError("缺少 userId")
    _validate_user_id(args.user_id)
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise UploadTxtError("token 为空")

    aes_day = date.today()
    if args.aes_date:
        try:
            aes_day = date.fromisoformat(args.aes_date)
        except ValueError as error:
            raise UploadTxtError("--aes-date 格式必须是 YYYY-MM-DD") from error
    aes_key = zy_aes_key_for(aes_day)

    resources: list[dict[str, Any]] = []
    uploaded_urls: list[str] = []
    note_root = ""
    timestamp = _timestamp_string(datetime.now())

    for index, generated in enumerate(plan.files, start=1):
        remote_full = (
            f"{generated.version_id}/{generated.remote_relative}"
        )
        print(
            f"[{index}/{len(plan.files)}] 上传 {remote_full} "
            f"({len(generated.data)} bytes) ...",
            flush=True,
        )
        url = _upload_to_oss(
            network=network,
            base_url=args.base_url,
            token=token,
            user_id=args.user_id,
            file_id=plan.file_id,
            remote_file_name=remote_full,
            data=generated.data,
            mime=_mime_type(generated.remote_relative),
            timeout=args.timeout,
        )
        suffix = f"/{remote_full}"
        if not url.endswith(suffix):
            raise UploadTxtError("上传返回的资源路径无法解析")
        if not note_root:
            note_root = url[: -len(suffix)]
        uploaded_urls.append(url)
        resources.append(
            {
                "id": (
                    f"{plan.logical_note_root}/{generated.version_id}/"
                    f"{generated.local_relative}"
                ),
                "fileId": plan.file_id,
                "pageName": (
                    f"{plan.logical_note_root}/{generated.version_id}"
                ),
                "pageIndex": generated.page_index,
                "md5": _md5_upper(generated.data),
                "resourceType": generated.resource_type,
                "ossImageUrl": url,
                "createTimeStamp": timestamp,
                "updateTimeStamp": timestamp,
                "toBeUploaded": False,
                "wasDeleted": False,
            }
        )

    print("保存资源清单 ...", flush=True)
    _post_encrypted_json(
        network=network,
        base_url=args.base_url,
        path="/CloudNotes/api/Resources/AddOrUpdate",
        payload=resources,
        token=token,
        timeout=args.timeout,
        aes_key=aes_key,
    )

    print("注册笔记 ...", flush=True)
    note_payload = {
        "fileId": plan.file_id,
        "fileName": plan.name,
        "parentId": args.parent_id or "0",
        "type": 12,
        "fileUrl": note_root + "/",
    }
    _post_encrypted_json(
        network=network,
        base_url=args.base_url,
        path="/CloudNotes/api/Notes/AddOrUpdate",
        payload=note_payload,
        token=token,
        timeout=args.timeout,
        aes_key=aes_key,
    )
    return {
        "fileId": plan.file_id,
        "fileName": plan.name,
        "parentId": note_payload["parentId"],
        "fileUrl": note_payload["fileUrl"],
        "resourceCount": len(resources),
        "uploadedUrls": uploaded_urls,
        "uploadedAt": _timestamp_string(datetime.now()),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _find_template_dir(value: str) -> Path:
    path = Path(value).expanduser().resolve()
    if (path / "page_mdb" / "data.mdb").is_file() and (
        path / "snapshot.bin"
    ).is_file():
        return path
    if (path / "native").is_dir():
        return _find_template_dir(str(path / "native"))
    for mdb in path.rglob("page_mdb/data.mdb"):
        candidate = mdb.parent.parent
        if (candidate / "snapshot.bin").is_file():
            return candidate
    raise UploadTxtError(
        f"找不到模板目录（需要 page_mdb/data.mdb、snapshot.bin、screenshot.png）：{path}"
    )


def _read_text_argument(args: argparse.Namespace) -> str:
    if args.text is not None:
        return args.text
    if args.text_file == "-":
        return sys.stdin.read()
    assert args.text_file is not None
    try:
        raw = Path(args.text_file).read_bytes()
    except OSError as error:
        raise UploadTxtError(f"无法读取文字文件：{error}") from error
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise UploadTxtError("文字文件必须使用 UTF-8 编码") from error


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "使用官方 MDB 模板生成中育云笔记文字页面，并在显式 --execute "
            "时上传。默认只写本地文件，不发送网络请求。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "安全提示：不加 --execute 不会发起任何请求。token 不写入产物。\n"
            "依赖：python -m pip install objectbox==5.0.0 pillow\n"
            "示例：\n"
            "  python upload_txt.py --text-file demo.txt --name 测试文字笔记 "
            "--user-id 32619\n"
            "  python upload_txt.py --text-file demo.txt --name 测试文字笔记 "
            "--user-id 32619 --token <token> --execute\n"
        ),
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--text", help="直接传入文字内容")
    source.add_argument(
        "--text-file",
        help="UTF-8 文字文件路径；传入 - 表示从标准输入读取",
    )
    parser.add_argument("--name", default=None, help="云笔记名称")
    parser.add_argument(
        "--output-dir",
        default="upload_txt_out",
        help="本地输出根目录（默认：upload_txt_out）",
    )
    parser.add_argument(
        "--template-dir",
        default=str(DEFAULT_TEMPLATE_DIR),
        help="官方 MDB 模板目录（默认：note91_template/native）",
    )
    parser.add_argument("--file-id", help="固定 note fileId；不填则生成 33 位 ID")
    parser.add_argument(
        "--version-base",
        type=int,
        help="版本目录起始毫秒时间戳；不填则使用当前时间",
    )
    parser.add_argument(
        "--user-id",
        default=os.environ.get("ZY_USER_ID", ""),
        help="登录账号的 userId（也支持环境变量 ZY_USER_ID）",
    )
    parser.add_argument(
        "--parent-id",
        default=os.environ.get("ZY_PARENT_ID", "0"),
        help="父文件夹 fileId，根目录为 0",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("ZY_API_BASE", DEFAULT_API_BASE),
        help="云笔记 API 根地址",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("ZY_TOKEN", ""),
        help="Bearer token 本身（建议用环境变量 ZY_TOKEN）",
    )
    parser.add_argument("--token-file", help="从文件读取 token")
    parser.add_argument(
        "--execute",
        action="store_true",
        help="真正执行网络请求；不加则只生成文件",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="覆盖已存在的本地 fileId 目录",
    )
    parser.add_argument(
        "--aes-date",
        help="覆盖 AES 日期，格式 YYYY-MM-DD",
    )
    parser.add_argument("--timeout", type=float, default=60.0, help="HTTP 超时秒数")
    parser.add_argument(
        "--font-size",
        type=float,
        default=None,
        help="文字字号（默认沿用模板的 TextInfo/Paint 字号）",
    )
    parser.add_argument(
        "--margin-right",
        type=float,
        default=DEFAULT_RIGHT_MARGIN,
        help="文字区域右侧留白（像素）",
    )
    parser.add_argument(
        "--margin-bottom",
        type=float,
        default=DEFAULT_BOTTOM_MARGIN,
        help="文字区域底部留白（像素）",
    )
    parser.add_argument(
        "--line-height-ratio",
        type=float,
        default=DEFAULT_LINE_HEIGHT_RATIO,
        help="行高相对字号倍数",
    )
    parser.add_argument(
        "--screenshot-font",
        help="生成 screenshot.png 使用的 TTF/TTC；也可用 UPLOAD_TXT_FONT",
    )
    return parser


def _validate_cli(args: argparse.Namespace) -> None:
    if args.text is None and args.text_file is None:
        raise UploadTxtError("必须提供 --text 或 --text-file")
    if args.name is not None and not args.name.strip():
        raise UploadTxtError("笔记名称不能为空")
    if not args.base_url.startswith(("http://", "https://")):
        raise UploadTxtError("--base-url 必须以 http:// 或 https:// 开头")
    if args.font_size is not None and not (1 <= args.font_size <= 1000):
        raise UploadTxtError("--font-size 超出合理范围")
    if not (0.5 <= args.line_height_ratio <= 5.0):
        raise UploadTxtError("--line-height-ratio 超出合理范围")
    if args.margin_right < 0 or args.margin_bottom < 0:
        raise UploadTxtError("边距不能为负数")
    if args.timeout <= 0:
        raise UploadTxtError("--timeout 必须大于 0")
    if args.file_id:
        _validate_file_id(args.file_id)
    if args.user_id:
        _validate_user_id(args.user_id)
    if args.token_file:
        try:
            args.token = Path(args.token_file).read_text(encoding="utf-8").strip()
        except OSError as error:
            raise UploadTxtError(f"无法读取 token 文件：{error}") from error
    if args.execute:
        if not args.token:
            raise UploadTxtError(
                "--execute 需要有效的 token（--token/ZY_TOKEN/--token-file）"
            )
        if not args.user_id:
            raise UploadTxtError("--execute 需要 --user-id 或 ZY_USER_ID")
    if args.aes_date:
        try:
            date.fromisoformat(args.aes_date)
        except ValueError as error:
            raise UploadTxtError("--aes-date 格式必须是 YYYY-MM-DD") from error


def _run(args: argparse.Namespace) -> int:
    _validate_cli(args)
    text = _read_text_argument(args)
    if len(text) > MAX_TEXT_CHARS:
        raise UploadTxtError("文字内容过长")

    if not args.name:
        if args.text_file and args.text_file != "-":
            args.name = Path(args.text_file).stem or "文字笔记"
        else:
            args.name = "文字笔记"

    template_dir = _find_template_dir(args.template_dir)
    template = _template_info(template_dir)

    timestamp = datetime.now()
    version_base = (
        args.version_base
        if args.version_base is not None
        else int(timestamp.timestamp() * 1000)
    )
    if version_base <= 0:
        raise UploadTxtError("--version-base 必须是正整数")
    file_id = args.file_id or _generate_file_id()

    plan_user_id = args.user_id or "LOCAL"
    plan = _build_plan(
        args=args,
        text=text,
        template=template,
        file_id=file_id,
        user_id=plan_user_id,
        version_base=version_base,
        timestamp=timestamp,
    )

    output_dir = Path(args.output_dir).expanduser()
    note_dir = (output_dir / file_id).resolve()
    if args.overwrite and note_dir.exists():
        output_resolved = output_dir.expanduser().resolve()
        if note_dir == output_resolved or output_resolved not in note_dir.parents:
            raise UploadTxtError("拒绝覆盖输出目录之外的路径")
        shutil.rmtree(note_dir)

    note_dir = _write_note_tree(plan, output_dir)
    _write_manifest(note_dir, plan, args)

    print(f"已生成：{note_dir}")
    print(
        f"文件：{len(plan.files)} 个，页面：{len(plan.pages)} 页，"
        f"fileId={plan.file_id}"
    )
    for page in plan.pages:
        print(
            f"  pageIndex={page.page_index} version={page.version_id} "
            f"pageId={page.page_id} lines={page.line_count} "
            f"chars={page.text_length}"
        )
    print(f"模板：{template_dir}")
    print(f"本地 manifest：{note_dir / '.upload_txt_manifest.json'}")

    if not args.execute:
        print("准备模式：没有发送任何网络请求。")
        return 0

    network = _Network(timeout=args.timeout)
    result = _upload_plan(plan=plan, args=args, network=network)
    result_path = note_dir / ".upload_txt_result.json"
    result_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"上传完成：fileUrl={result['fileUrl']}")
    print(f"资源数：{result['resourceCount']}")
    print(f"结果：{result_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _run(args)
    except UploadTxtError as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n已取消。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
