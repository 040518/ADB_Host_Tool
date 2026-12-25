# -*- coding: utf-8 -*-
"""CAN 底层通信后端：ctypes 直连 PCANBasic.dll（零第三方依赖）与内置虚拟回环通道。"""

from __future__ import annotations

import ctypes
import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class CanFrame:
    """单帧标准/扩展 CAN 报文。"""

    timestamp_ms: float
    can_id: int
    is_extended: bool = False
    is_rtr: bool = False
    dlc: int = 8
    data: bytes = b""
    direction: str = "RX"

    def id_str(self) -> str:
        return ("%08X" if self.is_extended else "%03X") % self.can_id

    def type_str(self) -> str:
        kind = "扩展" if self.is_extended else "标准"
        if self.is_rtr:
            kind += " RTR"
        return kind

    def data_hex(self) -> str:
        if self.is_rtr:
            return "(RTR)"
        return " ".join("%02X" % b for b in self.data[:self.dlc])


class CanBackend:
    """CAN 后端接口基类。"""

    def open(self, channel_id: int, bitrate_bps: int, listen_only: bool = False) -> Tuple[bool, str]:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def is_open(self) -> bool:
        return False

    def read_all(self, max_frames: int = 128) -> List[CanFrame]:
        return []

    def send(self, frame: CanFrame) -> Tuple[bool, str]:
        raise NotImplementedError

    def get_status(self) -> Tuple[str, str]:
        return "未连接", "idle"

    def reset_bus(self) -> Tuple[bool, str]:
        return True, "OK"


# ---------------------------------------------------------------------------
# PEAK PCAN-Basic API 常量与结构体（直连 System32\PCANBasic.dll）
# ---------------------------------------------------------------------------
VIRTUAL_CHANNEL_ID = 0xFFFF

PCAN_USB_CHANNELS: List[Tuple[int, str]] = [
    (0x51, "PCAN-USB 1"), (0x52, "PCAN-USB 2"), (0x53, "PCAN-USB 3"), (0x54, "PCAN-USB 4"),
    (0x55, "PCAN-USB 5"), (0x56, "PCAN-USB 6"), (0x57, "PCAN-USB 7"), (0x58, "PCAN-USB 8"),
    (0x509, "PCAN-USB 9"), (0x50A, "PCAN-USB 10"), (0x50B, "PCAN-USB 11"), (0x50C, "PCAN-USB 12"),
    (0x50D, "PCAN-USB 13"), (0x50E, "PCAN-USB 14"), (0x50F, "PCAN-USB 15"), (0x510, "PCAN-USB 16"),
]

PCAN_BAUDRATES: Dict[int, int] = {
    1000000: 0x0014,
    800000:  0x0016,
    500000:  0x001C,
    250000:  0x011C,
    125000:  0x031C,
    100000:  0x432F,
    50000:   0x472F,
    20000:   0x532F,
    10000:   0x672F,
    5000:    0x7F7F,
}

PCAN_MESSAGE_STANDARD = 0x00
PCAN_MESSAGE_RTR = 0x01
PCAN_MESSAGE_EXTENDED = 0x02

PCAN_LISTEN_ONLY = 0x08
PCAN_CHANNEL_CONDITION = 0x0D
PCAN_CHANNEL_AVAILABLE = 1
PCAN_CHANNEL_OCCUPIED = 2

PCAN_ERROR_OK = 0x00000
PCAN_ERROR_OVERRUN = 0x00002
PCAN_ERROR_BUSLIGHT = 0x00004
PCAN_ERROR_BUSHEAVY = 0x00008
PCAN_ERROR_BUSOFF = 0x00010
PCAN_ERROR_QRCVEMPTY = 0x00020
PCAN_ERROR_QOVERRUN = 0x00040
PCAN_ERROR_BUSPASSIVE = 0x40000


class TPCANMsg(ctypes.Structure):
    _fields_ = [
        ("ID", ctypes.c_uint32),
        ("MSGTYPE", ctypes.c_uint8),
        ("LEN", ctypes.c_uint8),
        ("DATA", ctypes.c_uint8 * 8),
    ]


class TPCANTimestamp(ctypes.Structure):
    _fields_ = [
        ("millis", ctypes.c_uint32),
        ("millis_overflow", ctypes.c_uint16),
        ("micros", ctypes.c_uint16),
    ]


class PcanBasicBackend(CanBackend):
    """基于 Windows PCANBasic.dll 的真实 PCAN-USB 后端。"""

    def __init__(self) -> None:
        self._dll = None
        self._load_error = ""
        self._channel: Optional[int] = None
        self._start_time = time.monotonic()
        self._load_dll()

    def _load_dll(self) -> None:
        if self._dll is not None:
            return
        try:
            self._dll = ctypes.WinDLL("PCANBasic.dll")
            self._load_error = ""
        except OSError as e:
            self._dll = None
            self._load_error = str(e)

    def error_text(self, code: int) -> str:
        if self._dll is None:
            return self._load_error or "未找到 PCANBasic.dll"
        buf = ctypes.create_string_buffer(256)
        self._dll.CAN_GetErrorText(ctypes.c_uint32(code), ctypes.c_uint16(0x09), buf)
        text = buf.value.decode("utf-8", "replace").strip()
        return text or ("PCAN 错误 0x%X" % code)

    def scan_channels(self) -> List[Tuple[int, str, bool]]:
        """返回检测到的 PCAN-USB 通道列表 [(channel_id, label, available)]。"""
        self._load_dll()
        if self._dll is None:
            return []
        found: List[Tuple[int, str, bool]] = []
        cond = ctypes.c_uint32(0)
        for ch_id, name in PCAN_USB_CHANNELS:
            rc = self._dll.CAN_GetValue(
                ctypes.c_uint16(ch_id),
                ctypes.c_uint8(PCAN_CHANNEL_CONDITION),
                ctypes.byref(cond),
                ctypes.c_uint32(4),
            )
            if rc == PCAN_ERROR_OK:
                if cond.value & PCAN_CHANNEL_AVAILABLE:
                    found.append((ch_id, "%s (可用)" % name, True))
                elif cond.value & PCAN_CHANNEL_OCCUPIED:
                    found.append((ch_id, "%s (被占用)" % name, False))
        return found

    def is_open(self) -> bool:
        return self._channel is not None

    def open(self, channel_id: int, bitrate_bps: int, listen_only: bool = False) -> Tuple[bool, str]:
        self._load_dll()
        if self._dll is None:
            return False, "未检测到 PCANBasic.dll（请确认已安装 PEAK 驱动）：%s" % self._load_error
        btr = PCAN_BAUDRATES.get(bitrate_bps)
        if btr is None:
            return False, "不支持的 PCAN 波特率: %s" % bitrate_bps

        self.close()
        rc = self._dll.CAN_Initialize(
            ctypes.c_uint16(channel_id),
            ctypes.c_uint16(btr),
            ctypes.c_uint8(0),
            ctypes.c_uint32(0),
            ctypes.c_uint16(0),
        )
        if rc != PCAN_ERROR_OK:
            return False, self.error_text(rc)

        self._channel = channel_id
        self._start_time = time.monotonic()

        if listen_only:
            val = ctypes.c_uint32(1)
            rc_lo = self._dll.CAN_SetValue(
                ctypes.c_uint16(channel_id),
                ctypes.c_uint8(PCAN_LISTEN_ONLY),
                ctypes.byref(val),
                ctypes.c_uint32(4),
            )
            if rc_lo != PCAN_ERROR_OK:
                self.close()
                return False, "设置只听模式失败：" + self.error_text(rc_lo)

        return True, "OK"

    def close(self) -> None:
        if self._dll is not None and self._channel is not None:
            self._dll.CAN_Uninitialize(ctypes.c_uint16(self._channel))
        self._channel = None

    def read_all(self, max_frames: int = 128) -> List[CanFrame]:
        if self._dll is None or self._channel is None:
            return []
        frames: List[CanFrame] = []
        msg = TPCANMsg()
        ts = TPCANTimestamp()
        for _ in range(max_frames):
            rc = self._dll.CAN_Read(
                ctypes.c_uint16(self._channel),
                ctypes.byref(msg),
                ctypes.byref(ts),
            )
            if rc == PCAN_ERROR_QRCVEMPTY:
                break
            if rc != PCAN_ERROR_OK:
                # 收到错误状态帧（不含有效数据时）跳过本次读取
                if rc & (PCAN_ERROR_BUSOFF | PCAN_ERROR_BUSHEAVY | PCAN_ERROR_BUSLIGHT | PCAN_ERROR_BUSPASSIVE):
                    break
                continue
            dlc = min(8, int(msg.LEN))
            timestamp_ms = (ts.millis + ts.millis_overflow * 4294967296.0) + ts.micros / 1000.0
            is_ext = bool(msg.MSGTYPE & PCAN_MESSAGE_EXTENDED)
            is_rtr = bool(msg.MSGTYPE & PCAN_MESSAGE_RTR)
            data = b"" if is_rtr else bytes(msg.DATA[:dlc])
            frames.append(CanFrame(
                timestamp_ms=timestamp_ms,
                can_id=int(msg.ID),
                is_extended=is_ext,
                is_rtr=is_rtr,
                dlc=dlc,
                data=data,
                direction="RX",
            ))
        return frames

    def send(self, frame: CanFrame) -> Tuple[bool, str]:
        if self._dll is None or self._channel is None:
            return False, "CAN 通道未打开"
        msg = TPCANMsg()
        msg.ID = int(frame.can_id)
        msg_type = PCAN_MESSAGE_EXTENDED if frame.is_extended else PCAN_MESSAGE_STANDARD
        if frame.is_rtr:
            msg_type |= PCAN_MESSAGE_RTR
        msg.MSGTYPE = msg_type
        dlc = max(0, min(8, int(frame.dlc if frame.is_rtr else len(frame.data))))
        msg.LEN = dlc
        for i in range(dlc):
            msg.DATA[i] = frame.data[i] if i < len(frame.data) else 0
        rc = self._dll.CAN_Write(ctypes.c_uint16(self._channel), ctypes.byref(msg))
        if rc != PCAN_ERROR_OK:
            return False, self.error_text(rc)
        return True, "OK"

    def get_status(self) -> Tuple[str, str]:
        if self._dll is None or self._channel is None:
            return "未连接", "idle"
        rc = self._dll.CAN_GetStatus(ctypes.c_uint16(self._channel))
        if rc == PCAN_ERROR_OK:
            return "总线正常 (OK)", "ok"
        if rc & PCAN_ERROR_BUSOFF:
            return "BUS-OFF (需复位)", "error"
        if rc & PCAN_ERROR_BUSHEAVY:
            return "BUS-HEAVY (错误偏多)", "error"
        if rc & PCAN_ERROR_BUSPASSIVE:
            return "BUS-PASSIVE", "warn"
        if rc & PCAN_ERROR_BUSLIGHT:
            return "BUS-LIGHT (轻微错误)", "warn"
        if rc & (PCAN_ERROR_OVERRUN | PCAN_ERROR_QOVERRUN):
            return "接收队列溢出", "warn"
        return self.error_text(rc), "warn"

    def reset_bus(self) -> Tuple[bool, str]:
        if self._dll is None or self._channel is None:
            return False, "CAN 通道未打开"
        rc = self._dll.CAN_Reset(ctypes.c_uint16(self._channel))
        if rc != PCAN_ERROR_OK:
            return False, self.error_text(rc)
        return True, "OK"


class VirtualCanBackend(CanBackend):
    """内置虚拟回环后端：无硬件时可自发自收并支持演示波形注入。"""

    def __init__(self) -> None:
        self._opened = False
        self._listen_only = False
        self._bitrate = 500000
        self._start_time = time.monotonic()
        self._rx_queue: deque[CanFrame] = deque(maxlen=2048)
        self._demo_enabled = False
        self._last_demo_tick = 0.0
        self._demo_step = 0

    def set_demo_enabled(self, enabled: bool) -> None:
        self._demo_enabled = bool(enabled)
        self._last_demo_tick = time.monotonic()

    def demo_enabled(self) -> bool:
        return self._demo_enabled

    def is_open(self) -> bool:
        return self._opened

    def open(self, channel_id: int, bitrate_bps: int, listen_only: bool = False) -> Tuple[bool, str]:
        self._opened = True
        self._bitrate = bitrate_bps
        self._listen_only = listen_only
        self._start_time = time.monotonic()
        self._rx_queue.clear()
        self._demo_step = 0
        self._last_demo_tick = self._start_time
        return True, "OK"

    def close(self) -> None:
        self._opened = False
        self._demo_enabled = False
        self._rx_queue.clear()

    def _now_ms(self) -> float:
        return (time.monotonic() - self._start_time) * 1000.0

    def read_all(self, max_frames: int = 128) -> List[CanFrame]:
        if not self._opened:
            return []
        if self._demo_enabled:
            now = time.monotonic()
            # 20ms 一批，模拟 STM32 机械臂 50Hz 关节角度遥测 (0x201) 与电压电流 (0x202)
            while now - self._last_demo_tick >= 0.02 and len(self._rx_queue) < 2000:
                self._last_demo_tick += 0.02
                t = self._demo_step * 0.02
                self._demo_step += 1
                ts = (self._last_demo_tick - self._start_time) * 1000.0
                j1 = int(round(450 * math.sin(2.0 * t)))          # +-45.0 deg (scale 0.1)
                j2 = int(round(300 * math.cos(1.5 * t)))          # +-30.0 deg
                j3 = int(round(250 * math.sin(3.0 * t + 0.7)))    # +-25.0 deg
                j4 = int(round(150 * math.sin(1.0 * t)))          # +-15.0 deg
                payload_201 = b"".join(
                    int(v).to_bytes(2, "little", signed=True) for v in (j1, j2, j3, j4)
                )
                self._rx_queue.append(CanFrame(ts, 0x201, False, False, 8, payload_201, "RX"))
                if self._demo_step % 5 == 0:  # 10 Hz 供电电流与状态帧 0x202
                    bus_v = int(round((12.0 + 0.15 * math.sin(4.0 * t)) * 100))
                    bus_a = int(round((0.85 + 0.45 * abs(math.cos(2.0 * t))) * 100))
                    payload_202 = (
                        bus_v.to_bytes(2, "little", signed=False)
                        + bus_a.to_bytes(2, "little", signed=True)
                        + bytes([0x01, 0x00, self._demo_step & 0xFF, 0x00])
                    )
                    self._rx_queue.append(CanFrame(ts, 0x202, False, False, 8, payload_202, "RX"))

        out: List[CanFrame] = []
        for _ in range(max_frames):
            if not self._rx_queue:
                break
            out.append(self._rx_queue.popleft())
        return out

    def send(self, frame: CanFrame) -> Tuple[bool, str]:
        if not self._opened:
            return False, "虚拟通道未打开"
        if self._listen_only:
            return False, "只听模式下禁止发送报文"
        rx_copy = CanFrame(
            timestamp_ms=self._now_ms(),
            can_id=frame.can_id,
            is_extended=frame.is_extended,
            is_rtr=frame.is_rtr,
            dlc=frame.dlc,
            data=frame.data[:frame.dlc],
            direction="RX",
        )
        self._rx_queue.append(rx_copy)
        return True, "OK"

    def get_status(self) -> Tuple[str, str]:
        if not self._opened:
            return "未连接", "idle"
        if self._listen_only:
            return "虚拟只听 (%d kbps)" % (self._bitrate // 1000), "ok"
        return "虚拟回环 (%d kbps)" % (self._bitrate // 1000), "ok"

    def reset_bus(self) -> Tuple[bool, str]:
        self._rx_queue.clear()
        return True, "OK"
