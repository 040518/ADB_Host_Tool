# -*- coding: utf-8 -*-
"""CAN 助手专项测试：后端逻辑、协议解析、配置读写与 PySide6 页面联动。"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import time

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _HERE)

from core import can_config
from core.can_backend import (
    CanFrame, PcanBasicBackend, VIRTUAL_CHANNEL_ID, VirtualCanBackend,
)
from core.can_signals import (
    SignalRule, builtin_signal_presets, decode_frame_signals,
    matches_id_filter, parse_can_id, parse_hex_bytes,
)

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        PASS.append(name)
        print("  [PASS] %s" % name)
    else:
        FAIL.append(name)
        print("  [FAIL] %s  -- %s" % (name, detail))


def test_signals() -> None:
    print("\n== 1. CAN ID / 数据解析与信号解码 ==")
    check("parse_can_id 标准帧 101h", parse_can_id("101h") == 0x101)
    check("parse_can_id 标准帧 0x7FF", parse_can_id("0x7FF") == 0x7FF)

    bad_std = False
    try:
        parse_can_id("800", is_extended=False)
    except ValueError:
        bad_std = True
    check("标准帧越界报错", bad_std)
    check("扩展帧允许 29-bit", parse_can_id("18DAF110", is_extended=True) == 0x18DAF110)

    check("parse_hex_bytes 正常解析", parse_hex_bytes("0x11, 22 33 ff") == b"\x11\x22\x33\xff")
    bad_hex = False
    try:
        parse_hex_bytes("11 22 33 44 55 66 77 88 99", max_len=8)
    except ValueError:
        bad_hex = True
    check("HEX 超过 8 字节报错", bad_hex)

    check("ID 过滤多值匹配", matches_id_filter(0x201, "101, 201") and not matches_id_filter(0x301, "101, 201"))
    check("ID 过滤掩码匹配", matches_id_filter(0x205, "200/7F0") and not matches_id_filter(0x215, "200/7F0"))
    check("ID 过滤区间匹配", matches_id_filter(0x150, "100-1FF") and not matches_id_filter(0x200, "100-1FF"))

    # 解码测试：小端 int16 + 大端 float32
    payload = struct.pack("<hhf", -250, 905, 3.5)
    frame = CanFrame(10.0, 0x201, False, False, 8, payload, "RX")
    rules = [
        SignalRule(True, 0x201, "J1", 0, "i16_le", 0.1, 0.0),
        SignalRule(True, 0x201, "J2", 2, "i16_le", 0.1, 1.0),
        SignalRule(True, 0x201, "F",  4, "f32_le", 1.0, 0.0),
        SignalRule(True, 0x201, "OOB", 6, "f32_le", 1.0, 0.0),  # 越界应安全忽略
        SignalRule(False, 0x201, "OFF", 0, "i16_le", 1.0, 0.0),
    ]
    decoded = decode_frame_signals(frame, rules)
    check("多通道信号解码准确且忽略禁用/越界规则",
          abs(decoded.get("J1", 0) - (-25.0)) < 1e-6
          and abs(decoded.get("J2", 0) - 91.5) < 1e-6
          and abs(decoded.get("F", 0) - 3.5) < 1e-6
          and "OOB" not in decoded and "OFF" not in decoded,
          repr(decoded))
    check("内置预设规则完整", len(builtin_signal_presets()) >= 3)


def test_config_and_backends() -> None:
    print("\n== 2. 配置持久化与 CAN 后端 ==")
    with tempfile.TemporaryDirectory() as tmp:
        cfg_file = os.path.join(tmp, "can_cfg.json")
        cfg = can_config.default_config()
        cfg["can"]["bitrate"] = 250000
        cfg["can"]["id_filter"] = "101,201"
        ok, _ = can_config.save_config(cfg, cfg_file)
        loaded = can_config.load_config(cfg_file)
        check("CAN 配置原子保存与读取",
              ok and loaded["can"]["bitrate"] == 250000 and loaded["can"]["id_filter"] == "101,201")

    vb = VirtualCanBackend()
    ok, _ = vb.open(VIRTUAL_CHANNEL_ID, 500000, listen_only=False)
    check("虚拟回环通道打开", ok and vb.is_open())
    ok_tx, _ = vb.send(CanFrame(0.0, 0x101, False, False, 4, b"\x01\x02\x03\x04", "TX"))
    rx = vb.read_all()
    check("虚拟回环自发自收", ok_tx and len(rx) == 1 and rx[0].can_id == 0x101 and rx[0].data == b"\x01\x02\x03\x04")

    vb.set_demo_enabled(True)
    time.sleep(0.05)
    demo_frames = vb.read_all()
    check("虚拟演示自动产生 0x201 波形帧",
          any(f.can_id == 0x201 and f.dlc == 8 for f in demo_frames),
          "count=%d" % len(demo_frames))
    vb.close()

    ok_lo, _ = vb.open(VIRTUAL_CHANNEL_ID, 500000, listen_only=True)
    ok_send_lo, _ = vb.send(CanFrame(0.0, 0x101, False, False, 1, b"\xAA", "TX"))
    check("只听模式禁止发送", ok_lo and not ok_send_lo)
    vb.close()

    pb = PcanBasicBackend()
    channels = pb.scan_channels()
    check("PCAN 扫描不崩溃", isinstance(channels, list))


def test_ui_page() -> None:
    print("\n== 3. MUXO+ CanPage 界面与波形集成 ==")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from ui import theme
    from ui.context import AppContext
    from ui.main_window import MainWindow

    orig_cfg_path = can_config.config_path
    with tempfile.TemporaryDirectory() as tmp_cfg_dir:
        can_config.config_path = lambda: os.path.join(tmp_cfg_dir, "can_assistant.json")
        try:
            app = QApplication.instance() or QApplication(sys.argv)
            settings = theme.load_settings()
            ctx = AppContext(settings)
            win = MainWindow(ctx)
            win.resize(1366, 820)
            win.show()

            win._switch_page("can")
            app.processEvents()
            page = win.pages.get("can")
            check("CanPage 成功加载且隐藏侧栏留出宽屏空间",
                  page is not None and not win.sidebar.isVisible() and not win.log_panel.isVisible())

            opened = page.open_can(channel_override=VIRTUAL_CHANNEL_ID, silent=True)
            check("界面打开虚拟回环 CAN 成功", opened and page.btn_connect.text() == "关闭 CAN")

            # 快捷发一帧 + 喂入 0x201 关节数据，验证接收表和波形
            page.ed_tx_id.setText("101")
            page.ed_tx_data.setText("AA BB CC DD")
            page.send_quick_frame()
            page._poll_tick()
            check("快捷发送后同时记录 TX 与 RX", page.tx_count >= 1 and page.rx_count >= 1,
                  "tx=%d rx=%d" % (page.tx_count, page.rx_count))

            demo_payload = struct.pack("<hhhh", 100, -200, 350, 50)
            page.ingest_frames([CanFrame(12.5, 0x201, False, False, 8, demo_payload, "RX")])
            page.ingest_frames([CanFrame(32.5, 0x201, False, False, 8, demo_payload, "RX")])
            app.processEvents()

            ch_names = page.wave.channel_names()
            check("CAN 帧成功解析出 J1_deg..J4_deg 波形",
                  all(n in ch_names for n in ("J1_deg", "J2_deg", "J3_deg", "J4_deg")) and page.wave._sample_index == 2,
                  repr(ch_names))
            check("接收监视表已聚合显示 0x201", page.tbl_rx.rowCount() >= 2, str(page.tbl_rx.rowCount()))

            # 切换滚动模式与 ID 过滤
            page.chk_overwrite.setChecked(False)
            app.processEvents()
            check("滚动模式切换正常", page.tbl_rx.rowCount() >= 2)
            page.ed_filter.setText("201")
            app.processEvents()
            filtered_ids = {page.tbl_rx.item(r, 2).text() for r in range(page.tbl_rx.rowCount())}
            check("ID 过滤只保留 201", filtered_ids == {"201"}, repr(filtered_ids))
            page.ed_filter.setText("")

            # 放大波形开关
            page._toggle_wave_focus(True)
            check("放大波形隐藏控制区与底部表格", page.control_panel.isHidden() and page.bottom_tabs.isHidden())
            page._toggle_wave_focus(False)
            check("恢复布局重新显示控制区与底部表格", not page.control_panel.isHidden() and not page.bottom_tabs.isHidden())

            # 模拟演示按钮自动启动并产生样本
            page.wave.clear()
            page.btn_demo.setChecked(True)
            page._toggle_demo(True)
            time.sleep(0.05)
            page._poll_tick()
            check("模拟演示产生 0x201/0x202 多通道波形", page.wave._sample_index >= 1 and len(page.wave.channel_names()) >= 4,
                  "samples=%d channels=%s" % (page.wave._sample_index, page.wave.channel_names()))

            page.shutdown()
            win.close()
        finally:
            can_config.config_path = orig_cfg_path


def main() -> int:
    test_signals()
    test_config_and_backends()
    test_ui_page()
    print("\n" + "=" * 50)
    print("CAN 测试汇总: PASS=%d  FAIL=%d" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
