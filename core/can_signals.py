# -*- coding: utf-8 -*-
"""CAN 协议工具：ID/HEX 校验、ID 过滤、多通道信号字节解析。不依赖 Qt。"""

from __future__ import annotations

import re
import struct
from dataclasses import asdict, dataclass
from typing import Dict, Iterable, List, Tuple

from core.can_backend import CanFrame

BITRATES: List[Tuple[str, int]] = [
    ("1 Mbps",   1000000),
    ("800 kbps", 800000),
    ("500 kbps", 500000),
    ("250 kbps", 250000),
    ("125 kbps", 125000),
    ("100 kbps", 100000),
    ("50 kbps",  50000),
    ("20 kbps",  20000),
    ("10 kbps",  10000),
    ("5 kbps",   5000),
]

DTYPE_SPECS: Dict[str, Tuple[str, str]] = {
    "u8":     ("uint8 (1B)",      "<B"),
    "i8":     ("int8 (1B)",       "<b"),
    "u16_le": ("uint16 小端 (2B)", "<H"),
    "u16_be": ("uint16 大端 (2B)", ">H"),
    "i16_le": ("int16 小端 (2B)",  "<h"),
    "i16_be": ("int16 大端 (2B)",  ">h"),
    "u32_le": ("uint32 小端 (4B)", "<I"),
    "u32_be": ("uint32 大端 (4B)", ">I"),
    "i32_le": ("int32 小端 (4B)",  "<i"),
    "i32_be": ("int32 大端 (4B)",  ">i"),
    "f32_le": ("float32 小端 (4B)", "<f"),
    "f32_be": ("float32 大端 (4B)", ">f"),
}


@dataclass
class SignalRule:
    """将指定 CAN ID 的载荷字节映射为一条实时波形曲线的解析规则。"""

    enabled: bool = True
    can_id: int = 0x201
    name: str = "J1_deg"
    start_byte: int = 0
    dtype: str = "i16_le"
    scale: float = 0.1
    offset: float = 0.0

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, object]) -> "SignalRule":
        dtype = str(raw.get("dtype", "i16_le"))
        if dtype not in DTYPE_SPECS:
            dtype = "i16_le"
        return cls(
            enabled=bool(raw.get("enabled", True)),
            can_id=int(raw.get("can_id", 0x201)),
            name=str(raw.get("name", "CH1")).strip() or "CH1",
            start_byte=max(0, min(7, int(raw.get("start_byte", 0)))),
            dtype=dtype,
            scale=float(raw.get("scale", 1.0)),
            offset=float(raw.get("offset", 0.0)),
        )


def parse_can_id(text: str, is_extended: bool = False) -> int:
    """解析十六进制 CAN ID（如 101、0x201、201h），并校验 11-bit / 29-bit 范围。"""
    s = text.strip().lower()
    if s.endswith("h"):
        s = s[:-1]
    if s.startswith("0x"):
        s = s[2:]
    if not s or not re.fullmatch(r"[0-9a-f]+", s):
        raise ValueError("CAN ID 必须是十六进制数字，如 101 或 0x201")
    val = int(s, 16)
    limit = 0x1FFFFFFF if is_extended else 0x7FF
    if val > limit:
        kind = "扩展帧(29-bit)" if is_extended else "标准帧(11-bit)"
        raise ValueError("%s ID 超出范围（最大 0x%X）" % (kind, limit))
    return val


def parse_hex_bytes(text: str, max_len: int = 8) -> bytes:
    """解析 HEX 数据区（如 '11 22 33 44' 或 '0x11,0x22'），长度上限 max_len。"""
    cleaned = re.sub(r"0[xX]", "", text)
    cleaned = re.sub(r"[^0-9a-fA-F]", "", cleaned)
    if len(cleaned) % 2:
        raise ValueError("数据 HEX 字符数为奇数，请补齐两位一字节")
    data = bytes.fromhex(cleaned) if cleaned else b""
    if len(data) > max_len:
        raise ValueError("标准 CAN 单帧最多 %d 字节（当前 %d 字节）" % (max_len, len(data)))
    return data


def format_hex_bytes(data: bytes) -> str:
    return " ".join("%02X" % b for b in data)


def matches_id_filter(can_id: int, filter_text: str) -> bool:
    """按十六进制 ID、区间(100-1FF)或掩码(100/7F0)实时过滤。空串表示全部通过。"""
    s = filter_text.strip()
    if not s:
        return True
    tokens = [tok for tok in re.split(r"[\s,;]+", s) if tok]
    if not tokens:
        return True
    for tok in tokens:
        try:
            if "/" in tok:
                id_part, mask_part = tok.split("/", 1)
                fid = parse_can_id(id_part, is_extended=True)
                mask = parse_can_id(mask_part, is_extended=True)
                if (can_id & mask) == (fid & mask):
                    return True
            elif "-" in tok:
                lo_s, hi_s = tok.split("-", 1)
                lo = parse_can_id(lo_s, is_extended=True)
                hi = parse_can_id(hi_s, is_extended=True)
                if lo <= can_id <= hi:
                    return True
            else:
                if can_id == parse_can_id(tok, is_extended=True):
                    return True
        except ValueError:
            # 过滤表达式未输入完整时，跳过当前无效片段避免崩溃
            continue
    return False


def decode_frame_signals(frame: CanFrame, rules: Iterable[SignalRule]) -> Dict[str, float]:
    """根据用户配置的信号规则，从一帧 CAN 报文中解析出多通道波形数据。"""
    if frame.is_rtr or not frame.data:
        return {}
    values: Dict[str, float] = {}
    for rule in rules:
        if not rule.enabled or rule.can_id != frame.can_id:
            continue
        spec = DTYPE_SPECS.get(rule.dtype)
        if spec is None:
            continue
        fmt = spec[1]
        size = struct.calcsize(fmt)
        end = rule.start_byte + size
        if end > len(frame.data):
            continue
        raw_val = struct.unpack(fmt, frame.data[rule.start_byte:end])[0]
        values[rule.name] = float(raw_val) * rule.scale + rule.offset
    return values


def builtin_signal_presets() -> Dict[str, List[SignalRule]]:
    """内置常用 CAN 波形解析预设模板。"""
    return {
        "机械臂 0x201 关节角 + 0x202 电源": [
            SignalRule(True, 0x201, "J1_deg", 0, "i16_le", 0.1, 0.0),
            SignalRule(True, 0x201, "J2_deg", 2, "i16_le", 0.1, 0.0),
            SignalRule(True, 0x201, "J3_deg", 4, "i16_le", 0.1, 0.0),
            SignalRule(True, 0x201, "J4_deg", 6, "i16_le", 0.1, 0.0),
            SignalRule(True, 0x202, "Bus_V",  0, "u16_le", 0.01, 0.0),
            SignalRule(True, 0x202, "Bus_A",  2, "i16_le", 0.01, 0.0),
        ],
        "双 float32 测试 (0x101)": [
            SignalRule(True, 0x101, "CH1_f32", 0, "f32_le", 1.0, 0.0),
            SignalRule(True, 0x101, "CH2_f32", 4, "f32_le", 1.0, 0.0),
        ],
        "4 字节无符号计数 (0x101 B0~B3)": [
            SignalRule(True, 0x101, "B0", 0, "u8", 1.0, 0.0),
            SignalRule(True, 0x101, "B1", 1, "u8", 1.0, 0.0),
            SignalRule(True, 0x101, "B2", 2, "u8", 1.0, 0.0),
            SignalRule(True, 0x101, "B3", 3, "u8", 1.0, 0.0),
        ],
    }
