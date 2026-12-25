# -*- coding: utf-8 -*-
"""CAN 助手页面：PCAN-View 式收发监视 + 周期发送列表 + 多通道实时波形解析。"""

from __future__ import annotations

import csv
import time
from collections import deque
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QColorDialog, QComboBox, QDialog,
    QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QSpinBox, QSplitter, QTableWidget,
    QTableWidgetItem, QTabWidget, QToolButton, QVBoxLayout, QWidget,
)

from core import can_config
from core.can_backend import (
    CanBackend, CanFrame, PcanBasicBackend, VIRTUAL_CHANNEL_ID, VirtualCanBackend,
)
from core.can_signals import (
    BITRATES, DTYPE_SPECS, SignalRule, builtin_signal_presets,
    decode_frame_signals, format_hex_bytes, matches_id_filter,
    parse_can_id, parse_hex_bytes,
)
from ui import theme
from ui.context import AppContext
from ui.serial_page import WaveformWidget, mono


class TxRuleDialog(QDialog):
    """新建/编辑发送条目对话框。"""

    def __init__(self, item: Optional[dict] = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("CAN 发送帧配置")
        self.setMinimumWidth(420)
        item = item or {}

        form = QFormLayout(self)
        self.ed_name = QLineEdit(str(item.get("name", "自定义发送帧")))
        self.ed_id = QLineEdit(str(item.get("can_id", "101")))
        self.ed_id.setPlaceholderText("十六进制，如 101 或 080")
        self.chk_ext = QCheckBox("扩展帧 (29-bit)")
        self.chk_ext.setChecked(bool(item.get("is_extended", False)))
        self.chk_rtr = QCheckBox("远程帧 (RTR)")
        self.chk_rtr.setChecked(bool(item.get("is_rtr", False)))
        self.ed_data = QLineEdit(str(item.get("data", "11 22 33 44 55 66 77 88")))
        self.ed_data.setFont(mono(10))
        self.sp_period = QSpinBox()
        self.sp_period.setRange(10, 600000)
        self.sp_period.setValue(int(item.get("period_ms", 500)))
        self.sp_period.setSuffix(" ms")

        flags_row = QHBoxLayout()
        flags_row.addWidget(self.chk_ext)
        flags_row.addWidget(self.chk_rtr)
        flags_row.addStretch(1)

        form.addRow("名称", self.ed_name)
        form.addRow("CAN ID (Hex)", self.ed_id)
        form.addRow("帧选项", flags_row)
        form.addRow("数据 (Hex)", self.ed_data)
        form.addRow("定时周期", self.sp_period)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        form.addRow(btns)

    def accept(self):
        try:
            cid = parse_can_id(self.ed_id.text(), self.chk_ext.isChecked())
            data = b"" if self.chk_rtr.isChecked() else parse_hex_bytes(self.ed_data.text(), 8)
        except ValueError as e:
            QMessageBox.warning(self, "参数错误", str(e))
            return
        self._validated = {
            "enabled": False,
            "name": self.ed_name.text().strip() or "帧 0x%X" % cid,
            "can_id": ("%08X" if self.chk_ext.isChecked() else "%03X") % cid,
            "is_extended": self.chk_ext.isChecked(),
            "is_rtr": self.chk_rtr.isChecked(),
            "data": format_hex_bytes(data),
            "period_ms": self.sp_period.value(),
        }
        super().accept()

    def value(self) -> dict:
        return dict(self._validated)


class SignalRuleDialog(QDialog):
    """新建/编辑 CAN 信号波形解析规则对话框。"""

    def __init__(self, rule: Optional[SignalRule] = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("CAN 波形解析规则")
        self.setMinimumWidth(420)
        rule = rule or SignalRule()

        form = QFormLayout(self)
        self.ed_id = QLineEdit("%03X" % rule.can_id)
        self.ed_name = QLineEdit(rule.name)
        self.sp_start = QSpinBox()
        self.sp_start.setRange(0, 7)
        self.sp_start.setValue(rule.start_byte)
        self.cmb_dtype = QComboBox()
        for code, (label, _fmt) in DTYPE_SPECS.items():
            self.cmb_dtype.addItem(label, code)
        idx = self.cmb_dtype.findData(rule.dtype)
        self.cmb_dtype.setCurrentIndex(max(0, idx))

        self.sp_scale = QDoubleSpinBox()
        self.sp_scale.setDecimals(6)
        self.sp_scale.setRange(-1e6, 1e6)
        self.sp_scale.setValue(rule.scale)
        self.sp_offset = QDoubleSpinBox()
        self.sp_offset.setDecimals(6)
        self.sp_offset.setRange(-1e6, 1e6)
        self.sp_offset.setValue(rule.offset)

        form.addRow("CAN ID (Hex)", self.ed_id)
        form.addRow("通道名称", self.ed_name)
        form.addRow("起始字节 (0~7)", self.sp_start)
        form.addRow("数据类型", self.cmb_dtype)
        form.addRow("缩放系数 (Scale)", self.sp_scale)
        form.addRow("偏移量 (Offset)", self.sp_offset)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        form.addRow(btns)

    def accept(self):
        try:
            cid = parse_can_id(self.ed_id.text(), is_extended=True)
        except ValueError as e:
            QMessageBox.warning(self, "规则错误", str(e))
            return
        name = self.ed_name.text().strip()
        if not name:
            QMessageBox.warning(self, "规则错误", "请输入通道名称")
            return
        self._rule = SignalRule(
            enabled=True,
            can_id=cid,
            name=name,
            start_byte=self.sp_start.value(),
            dtype=str(self.cmb_dtype.currentData()),
            scale=self.sp_scale.value(),
            offset=self.sp_offset.value(),
        )
        super().accept()

    def value(self) -> SignalRule:
        return self._rule


class CanPage(QWidget):
    """CAN 总线调试与多通道波形页。"""

    MAX_HISTORY = 10000

    def __init__(self, ctx: AppContext, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.config = can_config.load_config()
        self.pcan_backend = PcanBasicBackend()
        self.virtual_backend = VirtualCanBackend()
        self.backend: Optional[CanBackend] = None

        self.rx_count = 0
        self.tx_count = 0
        self._rx_history: deque[CanFrame] = deque(maxlen=self.MAX_HISTORY)
        self._rx_overwrite: Dict[Tuple[str, int, bool, bool], dict] = {}
        self._tx_next_due: Dict[int, float] = {}
        self._tx_sent_counts: Dict[int, int] = {}
        self._rules: List[SignalRule] = [
            SignalRule.from_dict(r) for r in self.config.get("signal_rules", [])
        ]

        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(20)
        self.poll_timer.timeout.connect(self._poll_tick)

        self.status_timer = QTimer(self)
        self.status_timer.setInterval(500)
        self.status_timer.timeout.connect(self._refresh_bus_status)

        self._build_ui()
        self._load_config_to_ui()
        self.refresh_channels()
        self._refresh_tx_table()
        self._refresh_rules_table()
        self._set_bus_badge("未连接", "idle")

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        root = QHBoxLayout(self)
        root.setContentsMargins(8, 7, 8, 7)
        root.setSpacing(6)

        # ---- 左侧参数侧栏（与串口助手风格一致） --------------------------
        self.control_panel = QGroupBox("CAN 总线与连接")
        self.control_panel.setFixedWidth(250)
        clay = QVBoxLayout(self.control_panel)
        clay.setContentsMargins(10, 14, 10, 10)
        clay.setSpacing(7)

        sec1 = QLabel("硬件通道")
        sec1.setStyleSheet("font-weight:600;color:#4FC1FF;")
        clay.addWidget(sec1)

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(6)
        form.setVerticalSpacing(7)

        self.cmb_channel = QComboBox()
        self.cmb_channel.setMinimumWidth(120)
        btn_ref = QToolButton()
        btn_ref.setIcon(theme.load_icon("refresh"))
        btn_ref.setToolTip("重新扫描 PCAN-USB 设备")
        btn_ref.clicked.connect(self.refresh_channels)
        ch_row = QWidget()
        ch_lay = QHBoxLayout(ch_row)
        ch_lay.setContentsMargins(0, 0, 0, 0)
        ch_lay.setSpacing(3)
        ch_lay.addWidget(self.cmb_channel, 1)
        ch_lay.addWidget(btn_ref)
        form.addRow("通道", ch_row)

        self.cmb_bitrate = QComboBox()
        for label, bps in BITRATES:
            self.cmb_bitrate.addItem(label, bps)
        form.addRow("波特率", self.cmb_bitrate)
        clay.addLayout(form)

        self.chk_listen_only = QCheckBox("只听模式 (Listen-Only)")
        self.chk_listen_only.setToolTip("仅监听总线不回 ACK、不发任何帧")
        clay.addWidget(self.chk_listen_only)

        sec2 = QLabel("过滤与状态")
        sec2.setStyleSheet("font-weight:600;color:#4FC1FF;margin-top:6px;")
        clay.addWidget(sec2)

        self.ed_filter = QLineEdit()
        self.ed_filter.setPlaceholderText("ID过滤: 101, 201 或 200/7F0")
        self.ed_filter.textChanged.connect(lambda _t: self._rebuild_rx_table())
        clay.addWidget(self.ed_filter)

        btn_row = QHBoxLayout()
        self.btn_connect = QPushButton("打开 CAN")
        self.btn_connect.setIcon(theme.load_icon("plug"))
        self.btn_connect.clicked.connect(self.toggle_connection)
        btn_row.addWidget(self.btn_connect, 1)

        self.btn_reset = QPushButton("复位")
        self.btn_reset.setObjectName("Secondary")
        self.btn_reset.setToolTip("复位 CAN 控制器（从 BUS-OFF 恢复）")
        self.btn_reset.clicked.connect(self.reset_bus)
        btn_row.addWidget(self.btn_reset)
        clay.addLayout(btn_row)

        self.lbl_state = QLabel("未连接")
        self.lbl_state.setObjectName("Badge")
        self.lbl_state.setAlignment(Qt.AlignCenter)
        clay.addWidget(self.lbl_state)

        self.lbl_counter = QLabel("RX 0 帧  |  TX 0 帧")
        self.lbl_counter.setObjectName("Hint")
        self.lbl_counter.setAlignment(Qt.AlignCenter)
        clay.addWidget(self.lbl_counter)

        hint = QLabel(
            "接线提示：\n"
            "• 2 台直连：分析仪拨 120R\n"
            "• RK3568+STM32+分析仪：拨 0R\n"
            "• 务必三端共地 (GND)"
        )
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        clay.addWidget(hint)
        clay.addStretch(1)
        root.addWidget(self.control_panel)

        # ---- 右侧上下分栏（波形区 + 收发/规则标签页） -----------------------
        vertical = QSplitter(Qt.Vertical)
        vertical.setChildrenCollapsible(False)
        self.can_splitter = vertical

        self.wave_box = QGroupBox("CAN 多通道实时波形")
        wlay = QVBoxLayout(self.wave_box)
        wlay.setContentsMargins(6, 10, 6, 6)

        wtools = QHBoxLayout()
        self.btn_pause = QPushButton("暂停绘制")
        self.btn_pause.setCheckable(True)
        self.btn_pause.clicked.connect(self._toggle_pause)
        wtools.addWidget(self.btn_pause)

        clear_wave = QPushButton("清空波形")
        clear_wave.setObjectName("Secondary")
        clear_wave.clicked.connect(lambda: self.wave.clear())
        wtools.addWidget(clear_wave)

        self.chk_auto_scale = QCheckBox("自动量程")
        self.chk_auto_scale.setChecked(True)
        self.chk_auto_scale.toggled.connect(self._auto_scale_changed)
        wtools.addWidget(self.chk_auto_scale)

        self.btn_demo = QPushButton("模拟演示")
        self.btn_demo.setObjectName("Secondary")
        self.btn_demo.setCheckable(True)
        self.btn_demo.setToolTip("无硬件时用虚拟回环通道实时生成 0x201 机械臂关节角度与 0x202 电源波形")
        self.btn_demo.clicked.connect(self._toggle_demo)
        wtools.addWidget(self.btn_demo)

        wtools.addStretch(1)
        self.lbl_samples = QLabel("0 样本 / 0 通道")
        self.lbl_samples.setObjectName("Hint")
        wtools.addWidget(self.lbl_samples)

        self.btn_wave_focus = QPushButton("放大波形")
        self.btn_wave_focus.setCheckable(True)
        self.btn_wave_focus.clicked.connect(self._toggle_wave_focus)
        wtools.addWidget(self.btn_wave_focus)
        wlay.addLayout(wtools)

        wrow = QHBoxLayout()
        self.wave = WaveformWidget()
        self.wave.channelsChanged.connect(self._sync_channel_list)
        wrow.addWidget(self.wave, 1)

        self.lst_channels = QListWidget()
        self.lst_channels.setFixedWidth(175)
        self.lst_channels.itemChanged.connect(self._channel_changed)
        self.lst_channels.itemDoubleClicked.connect(lambda _it: self.choose_channel_color())
        ch_tools = QVBoxLayout()
        ch_tools.setSpacing(4)
        ch_tools.addWidget(self.lst_channels, 1)
        cbtns = QHBoxLayout()
        cbtns.setSpacing(4)
        b_col = QPushButton("改色")
        b_col.setObjectName("Secondary")
        b_col.clicked.connect(self.choose_channel_color)
        b_rst = QPushButton("重置")
        b_rst.setObjectName("Secondary")
        b_rst.clicked.connect(self.reset_channel_colors)
        cbtns.addWidget(b_col)
        cbtns.addWidget(b_rst)
        ch_tools.addLayout(cbtns)
        wrow.addLayout(ch_tools)
        wlay.addLayout(wrow, 1)
        vertical.addWidget(self.wave_box)

        # ---- 底部三标签页：接收监视 / 发送列表 / 波形解析规则 --------------
        self.bottom_tabs = QTabWidget()
        self.bottom_tabs.setDocumentMode(True)
        self.bottom_tabs.addTab(self._build_rx_tab(), "接收监视")
        self.bottom_tabs.addTab(self._build_tx_tab(), "发送列表")
        self.bottom_tabs.addTab(self._build_rules_tab(), "波形解析规则")
        vertical.addWidget(self.bottom_tabs)
        vertical.setSizes([480, 390])

        root.addWidget(vertical, 1)

    def _build_rx_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        self.chk_overwrite = QCheckBox("按 ID 覆盖聚合 (PCAN-View 模式)")
        self.chk_overwrite.setChecked(True)
        self.chk_overwrite.toggled.connect(lambda _c: self._rebuild_rx_table())
        bar.addWidget(self.chk_overwrite)

        self.chk_rx_pause = QCheckBox("暂停刷表")
        bar.addWidget(self.chk_rx_pause)
        bar.addStretch(1)

        btn_clr = QPushButton("清空")
        btn_clr.setObjectName("Secondary")
        btn_clr.clicked.connect(self.clear_receive)
        bar.addWidget(btn_clr)

        btn_exp = QPushButton("导出 CSV")
        btn_exp.setObjectName("Secondary")
        btn_exp.clicked.connect(self.export_csv)
        bar.addWidget(btn_exp)
        lay.addLayout(bar)

        self.tbl_rx = QTableWidget(0, 7)
        self.tbl_rx.setHorizontalHeaderLabels(
            ["周期/时间(ms)", "方向", "CAN ID", "类型", "DLC", "数据 (HEX)", "计数"]
        )
        self.tbl_rx.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_rx.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tbl_rx.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_rx.verticalHeader().setVisible(False)
        hdr = self.tbl_rx.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.Stretch)
        hdr.setSectionResizeMode(6, QHeaderView.ResizeToContents)
        lay.addWidget(self.tbl_rx, 1)
        return w

    def _build_tx_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)

        # 顶部单发栏
        quick = QHBoxLayout()
        quick.addWidget(QLabel("ID(Hex)"))
        self.ed_tx_id = QLineEdit("101")
        self.ed_tx_id.setFixedWidth(82)
        self.ed_tx_id.setFont(mono(10))
        quick.addWidget(self.ed_tx_id)

        self.chk_tx_ext = QCheckBox("扩展帧")
        quick.addWidget(self.chk_tx_ext)
        self.chk_tx_rtr = QCheckBox("RTR")
        quick.addWidget(self.chk_tx_rtr)

        quick.addWidget(QLabel("数据"))
        self.ed_tx_data = QLineEdit("11 22 33 44 55 66 77 88")
        self.ed_tx_data.setFont(mono(10))
        quick.addWidget(self.ed_tx_data, 1)

        btn_send = QPushButton("发送一帧")
        btn_send.setIcon(theme.load_icon("send"))
        btn_send.clicked.connect(self.send_quick_frame)
        quick.addWidget(btn_send)
        lay.addLayout(quick)

        # 发送列表工具栏
        tbar = QHBoxLayout()
        for label, slot in (
            ("新建", self.add_tx_item),
            ("编辑", self.edit_tx_item),
            ("删除", self.delete_tx_item),
            ("单发选中", self.send_selected_tx_item),
            ("全部停止周期发送", self.stop_all_tx_loops),
        ):
            b = QPushButton(label)
            b.setObjectName("Secondary")
            b.clicked.connect(slot)
            tbar.addWidget(b)
        tbar.addStretch(1)
        lay.addLayout(tbar)

        self.tbl_tx = QTableWidget(0, 7)
        self.tbl_tx.setHorizontalHeaderLabels(
            ["定时启用", "名称", "ID", "类型", "数据 (HEX)", "周期 (ms)", "已发"]
        )
        self.tbl_tx.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_tx.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tbl_tx.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_tx.verticalHeader().setVisible(False)
        self.tbl_tx.itemChanged.connect(self._tx_item_toggled)
        self.tbl_tx.doubleClicked.connect(lambda _idx: self.send_selected_tx_item())
        thdr = self.tbl_tx.horizontalHeader()
        thdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        thdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        thdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        thdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        thdr.setSectionResizeMode(4, QHeaderView.Stretch)
        thdr.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        thdr.setSectionResizeMode(6, QHeaderView.ResizeToContents)
        lay.addWidget(self.tbl_tx, 1)
        return w

    def _build_rules_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("预设模板"))
        self.cmb_preset = QComboBox()
        for name in builtin_signal_presets():
            self.cmb_preset.addItem(name)
        bar.addWidget(self.cmb_preset)

        btn_apply = QPushButton("应用预设")
        btn_apply.setObjectName("Secondary")
        btn_apply.clicked.connect(self.apply_signal_preset)
        bar.addWidget(btn_apply)

        btn_add = QPushButton("新建规则")
        btn_add.setObjectName("Secondary")
        btn_add.clicked.connect(self.add_signal_rule)
        bar.addWidget(btn_add)

        btn_del = QPushButton("删除选中")
        btn_del.setObjectName("Secondary")
        btn_del.clicked.connect(self.delete_signal_rule)
        bar.addWidget(btn_del)
        bar.addStretch(1)
        lay.addLayout(bar)

        self.tbl_rules = QTableWidget(0, 7)
        self.tbl_rules.setHorizontalHeaderLabels(
            ["启用", "CAN ID", "通道名", "起始字节", "数据类型", "缩放", "偏移"]
        )
        self.tbl_rules.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_rules.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tbl_rules.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_rules.verticalHeader().setVisible(False)
        self.tbl_rules.itemChanged.connect(self._rule_item_toggled)
        rhdr = self.tbl_rules.horizontalHeader()
        for col in range(7):
            rhdr.setSectionResizeMode(col, QHeaderView.Stretch if col in (2, 4) else QHeaderView.ResizeToContents)
        lay.addWidget(self.tbl_rules, 1)
        return w

    # ------------------------------------------------------------ 配置读写
    def _load_config_to_ui(self):
        c = self.config.get("can", {})
        bps = int(c.get("bitrate", 500000))
        idx = self.cmb_bitrate.findData(bps)
        self.cmb_bitrate.setCurrentIndex(max(0, idx))
        self.chk_listen_only.setChecked(bool(c.get("listen_only", False)))
        self.chk_overwrite.setChecked(bool(c.get("overwrite_mode", True)))
        self.ed_filter.setText(str(c.get("id_filter", "")))
        for name, color in (self.config.get("channel_colors") or {}).items():
            self.wave.set_channel_color(str(name), str(color))

    def _save_config(self):
        self.config["can"] = {
            "channel": self.cmb_channel.currentData() or VIRTUAL_CHANNEL_ID,
            "bitrate": int(self.cmb_bitrate.currentData() or 500000),
            "listen_only": self.chk_listen_only.isChecked(),
            "overwrite_mode": self.chk_overwrite.isChecked(),
            "id_filter": self.ed_filter.text().strip(),
        }
        self.config["signal_rules"] = [r.to_dict() for r in self._rules]
        self.config["channel_colors"] = dict(self.wave._colors)
        can_config.save_config(self.config)

    # ------------------------------------------------------------ 通道管理
    def refresh_channels(self):
        prev = self.cmb_channel.currentData()
        if prev is None:
            prev = self.config.get("can", {}).get("channel", VIRTUAL_CHANNEL_ID)
        self.cmb_channel.blockSignals(True)
        self.cmb_channel.clear()
        real_channels = self.pcan_backend.scan_channels()
        for ch_id, label, _avail in real_channels:
            self.cmb_channel.addItem(label, ch_id)
        if not real_channels:
            self.cmb_channel.addItem("PCAN-USB 1 (未检测到硬件)", 0x51)
        self.cmb_channel.addItem("虚拟回环 (模拟演示)", VIRTUAL_CHANNEL_ID)

        if real_channels:
            target = real_channels[0][0]
            if prev and any(c[0] == prev for c in real_channels):
                target = prev
        else:
            target = VIRTUAL_CHANNEL_ID if prev == VIRTUAL_CHANNEL_ID else VIRTUAL_CHANNEL_ID
        idx = self.cmb_channel.findData(target)
        self.cmb_channel.setCurrentIndex(max(0, idx))
        self.cmb_channel.blockSignals(False)

    def _set_bus_badge(self, text: str, level: str):
        self.lbl_state.setText(text)
        obj = {"ok": "BadgeOk", "warn": "BadgeWarn", "error": "BadgeErr"}.get(level, "Badge")
        if obj == "BadgeWarn":
            obj = "Badge"
        self.lbl_state.setObjectName(obj)
        self.lbl_state.style().unpolish(self.lbl_state)
        self.lbl_state.style().polish(self.lbl_state)

    def toggle_connection(self):
        if self.backend is not None and self.backend.is_open():
            self.close_can()
        else:
            self.open_can()

    def open_can(self, channel_override: Optional[int] = None, silent: bool = False) -> bool:
        if channel_override is not None:
            idx = self.cmb_channel.findData(channel_override)
            if idx >= 0:
                self.cmb_channel.setCurrentIndex(idx)
        ch_id = int(self.cmb_channel.currentData() or VIRTUAL_CHANNEL_ID)
        bps = int(self.cmb_bitrate.currentData() or 500000)
        listen_only = self.chk_listen_only.isChecked()

        self.close_can(silent=True)
        backend: CanBackend = (
            self.virtual_backend if ch_id == VIRTUAL_CHANNEL_ID else self.pcan_backend
        )
        ok, msg = backend.open(ch_id, bps, listen_only=listen_only)
        if not ok:
            self._set_bus_badge("打开失败", "error")
            if not silent:
                QMessageBox.warning(self, "打开 CAN 失败", msg)
            return False

        self.backend = backend
        self.btn_connect.setText("关闭 CAN")
        self.btn_connect.setIcon(theme.load_icon("unplug"))
        self.cmb_channel.setEnabled(False)
        self.cmb_bitrate.setEnabled(False)
        self.chk_listen_only.setEnabled(False)
        self.poll_timer.start()
        self.status_timer.start()
        self._refresh_bus_status()
        self.ctx.log("CAN 已打开：%s @ %d kbps" % (self.cmb_channel.currentText(), bps // 1000), "ok")
        self._save_config()
        return True

    def close_can(self, silent: bool = False):
        self.poll_timer.stop()
        self.status_timer.stop()
        self.stop_all_tx_loops()
        self.btn_demo.setChecked(False)
        if self.backend is not None:
            was_open = self.backend.is_open()
            self.backend.close()
            self.backend = None
            if was_open and not silent:
                self.ctx.log("CAN 已关闭")
        self.btn_connect.setText("打开 CAN")
        self.btn_connect.setIcon(theme.load_icon("plug"))
        self.cmb_channel.setEnabled(True)
        self.cmb_bitrate.setEnabled(True)
        self.chk_listen_only.setEnabled(True)
        self._set_bus_badge("未连接", "idle")

    def reset_bus(self):
        if self.backend is None or not self.backend.is_open():
            return
        ok, msg = self.backend.reset_bus()
        if not ok:
            QMessageBox.warning(self, "复位总线", msg)
        else:
            self._refresh_bus_status()
            self.ctx.log("CAN 总线已复位", "ok")

    def _refresh_bus_status(self):
        if self.backend is None or not self.backend.is_open():
            return
        text, level = self.backend.get_status()
        self._set_bus_badge(text, level)

    # ------------------------------------------------------------ 轮询收发与波形
    def _poll_tick(self):
        if self.backend is None or not self.backend.is_open():
            return
        # 1. 处理定期发送任务
        now = time.monotonic()
        for row, item in enumerate(self.config.get("tx_items", [])):
            if not item.get("enabled"):
                continue
            due = self._tx_next_due.get(row, 0.0)
            if now >= due:
                period_s = max(0.01, int(item.get("period_ms", 500)) / 1000.0)
                self._tx_next_due[row] = now + period_s
                self._send_tx_dict(item, row_idx=row, silent=True)

        # 2. 批量拉取接收帧
        frames = self.backend.read_all(128)
        if frames:
            self.ingest_frames(frames)

    def ingest_frames(self, frames: List[CanFrame]):
        """统一接收入口（真实 PCAN、虚拟回环与测试共用）。"""
        filter_expr = self.ed_filter.text()
        paused_tbl = self.chk_rx_pause.isChecked()
        overwrite = self.chk_overwrite.isChecked()
        wave_changed = False

        for frame in frames:
            if frame.direction == "RX":
                self.rx_count += 1
            if not matches_id_filter(frame.can_id, filter_expr):
                continue
            self._rx_history.append(frame)

            decoded = decode_frame_signals(frame, self._rules)
            if decoded:
                self.wave.add_frame(decoded)
                wave_changed = True

            if not paused_tbl:
                if overwrite:
                    self._upsert_overwrite_row(frame)
                else:
                    self._append_scroll_row(frame)

        self._update_counter()
        if wave_changed:
            self.lbl_samples.setText("%d 样本 / %d 通道" % (
                self.wave._sample_index, len(self.wave.channel_names())))

    def _upsert_overwrite_row(self, frame: CanFrame):
        key = (frame.direction, frame.can_id, frame.is_extended, frame.is_rtr)
        entry = self._rx_overwrite.get(key)
        if entry is None:
            row = self.tbl_rx.rowCount()
            self.tbl_rx.insertRow(row)
            entry = {"row": row, "count": 1, "last_ts": frame.timestamp_ms, "period": 0.0}
            self._rx_overwrite[key] = entry
        else:
            dt = frame.timestamp_ms - entry["last_ts"]
            if dt >= 0:
                entry["period"] = dt if entry["period"] == 0.0 else (0.7 * entry["period"] + 0.3 * dt)
            entry["last_ts"] = frame.timestamp_ms
            entry["count"] += 1
            row = entry["row"]

        vals = [
            "%.1f" % entry["period"] if entry["count"] > 1 else "—",
            frame.direction,
            frame.id_str(),
            frame.type_str(),
            str(frame.dlc),
            frame.data_hex(),
            str(entry["count"]),
        ]
        self._set_rx_row_cells(row, vals, frame.direction)

    def _append_scroll_row(self, frame: CanFrame):
        if self.tbl_rx.rowCount() >= 2000:
            self.tbl_rx.removeRow(0)
        row = self.tbl_rx.rowCount()
        self.tbl_rx.insertRow(row)
        vals = [
            "%.1f" % frame.timestamp_ms,
            frame.direction,
            frame.id_str(),
            frame.type_str(),
            str(frame.dlc),
            frame.data_hex(),
            "#%d" % (self.rx_count if frame.direction == "RX" else self.tx_count),
        ]
        self._set_rx_row_cells(row, vals, frame.direction)
        self.tbl_rx.scrollToBottom()

    def _set_rx_row_cells(self, row: int, vals: List[str], direction: str):
        fg = QColor("#4EC9B0") if direction == "RX" else QColor("#4FC1FF")
        for col, text in enumerate(vals):
            it = self.tbl_rx.item(row, col)
            if it is None:
                it = QTableWidgetItem(text)
                if col in (1, 2, 5):
                    it.setFont(mono(9))
                if col == 1:
                    it.setForeground(fg)
                self.tbl_rx.setItem(row, col, it)
            else:
                it.setText(text)

    def _rebuild_rx_table(self):
        self.tbl_rx.setRowCount(0)
        self._rx_overwrite.clear()
        overwrite = self.chk_overwrite.isChecked()
        flt = self.ed_filter.text()
        items = [f for f in self._rx_history if matches_id_filter(f.can_id, flt)]
        if not overwrite:
            items = items[-500:]
        for f in items:
            if overwrite:
                self._upsert_overwrite_row(f)
            else:
                self._append_scroll_row(f)

    def clear_receive(self):
        self._rx_history.clear()
        self._rx_overwrite.clear()
        self.tbl_rx.setRowCount(0)
        self.rx_count = 0
        self.tx_count = 0
        self._update_counter()

    def export_csv(self):
        if not self._rx_history:
            QMessageBox.information(self, "导出 CSV", "当前没有可导出的报文。")
            return
        path, _ = QFileDialog.getSaveFileName(self, "导出 CAN 报文", "can_log.csv", "CSV (*.csv)")
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f)
                writer.writerow(["Timestamp_ms", "Direction", "CAN_ID", "Type", "DLC", "Data_HEX"])
                for frame in self._rx_history:
                    writer.writerow([
                        "%.3f" % frame.timestamp_ms,
                        frame.direction,
                        frame.id_str(),
                        frame.type_str(),
                        frame.dlc,
                        frame.data_hex(),
                    ])
            self.ctx.log("已导出 CAN 报文 %d 条 -> %s" % (len(self._rx_history), path), "ok")
        except OSError as e:
            QMessageBox.warning(self, "导出失败", str(e))

    def _update_counter(self):
        self.lbl_counter.setText("RX %d 帧  |  TX %d 帧" % (self.rx_count, self.tx_count))

    # ------------------------------------------------------------ 发送控制
    def send_frame(self, frame: CanFrame, silent: bool = False) -> bool:
        if self.backend is None or not self.backend.is_open():
            if not silent:
                QMessageBox.information(self, "发送失败", "请先打开 CAN 通道。")
            return False
        ok, msg = self.backend.send(frame)
        if not ok:
            if not silent:
                QMessageBox.warning(self, "发送失败", msg)
            return False
        self.tx_count += 1
        tx_record = CanFrame(
            timestamp_ms=frame.timestamp_ms,
            can_id=frame.can_id,
            is_extended=frame.is_extended,
            is_rtr=frame.is_rtr,
            dlc=frame.dlc,
            data=frame.data,
            direction="TX",
        )
        self._rx_history.append(tx_record)
        if not self.chk_rx_pause.isChecked() and matches_id_filter(tx_record.can_id, self.ed_filter.text()):
            if self.chk_overwrite.isChecked():
                self._upsert_overwrite_row(tx_record)
            else:
                self._append_scroll_row(tx_record)
        self._update_counter()
        return True

    def send_quick_frame(self):
        ext = self.chk_tx_ext.isChecked()
        rtr = self.chk_tx_rtr.isChecked()
        try:
            cid = parse_can_id(self.ed_tx_id.text(), is_extended=ext)
            data = b"" if rtr else parse_hex_bytes(self.ed_tx_data.text(), 8)
        except ValueError as e:
            QMessageBox.warning(self, "发送参数错误", str(e))
            return
        frame = CanFrame(
            timestamp_ms=0.0,
            can_id=cid,
            is_extended=ext,
            is_rtr=rtr,
            dlc=8 if rtr else len(data),
            data=data,
            direction="TX",
        )
        self.send_frame(frame)

    def _send_tx_dict(self, item: dict, row_idx: Optional[int] = None, silent: bool = False) -> bool:
        ext = bool(item.get("is_extended", False))
        rtr = bool(item.get("is_rtr", False))
        try:
            cid = parse_can_id(str(item.get("can_id", "101")), is_extended=ext)
            data = b"" if rtr else parse_hex_bytes(str(item.get("data", "")), 8)
        except ValueError as e:
            if not silent:
                QMessageBox.warning(self, "发送条目错误", str(e))
            return False
        ok = self.send_frame(CanFrame(
            timestamp_ms=0.0, can_id=cid, is_extended=ext, is_rtr=rtr,
            dlc=8 if rtr else len(data), data=data, direction="TX",
        ), silent=silent)
        if ok and row_idx is not None:
            self._tx_sent_counts[row_idx] = self._tx_sent_counts.get(row_idx, 0) + 1
            cell = self.tbl_tx.item(row_idx, 6)
            if cell is not None:
                cell.setText(str(self._tx_sent_counts[row_idx]))
        return ok

    def _refresh_tx_table(self):
        self.tbl_tx.blockSignals(True)
        items = self.config.get("tx_items", [])
        self.tbl_tx.setRowCount(len(items))
        for row, item in enumerate(items):
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            chk.setCheckState(Qt.Checked if item.get("enabled") else Qt.Unchecked)
            self.tbl_tx.setItem(row, 0, chk)
            kind = ("扩展" if item.get("is_extended") else "标准") + (" RTR" if item.get("is_rtr") else "")
            vals = [
                str(item.get("name", "")),
                str(item.get("can_id", "")),
                kind,
                str(item.get("data", "")),
                str(item.get("period_ms", 500)),
                str(self._tx_sent_counts.get(row, 0)),
            ]
            for idx, v in enumerate(vals, start=1):
                it = QTableWidgetItem(v)
                if idx in (2, 4):
                    it.setFont(mono(9))
                self.tbl_tx.setItem(row, idx, it)
        self.tbl_tx.blockSignals(False)

    def _tx_item_toggled(self, item: QTableWidgetItem):
        if item.column() != 0:
            return
        row = item.row()
        items = self.config.get("tx_items", [])
        if row < 0 or row >= len(items):
            return
        enabled = item.checkState() == Qt.Checked
        if enabled and (self.backend is None or not self.backend.is_open()):
            self.tbl_tx.blockSignals(True)
            item.setCheckState(Qt.Unchecked)
            self.tbl_tx.blockSignals(False)
            QMessageBox.information(self, "定时发送", "请先打开 CAN 通道后再勾选定时发送。")
            return
        items[row]["enabled"] = enabled
        if enabled:
            self._tx_next_due[row] = time.monotonic()

    def add_tx_item(self):
        dlg = TxRuleDialog(parent=self)
        if dlg.exec() == QDialog.Accepted:
            self.config.setdefault("tx_items", []).append(dlg.value())
            self._refresh_tx_table()
            self._save_config()

    def edit_tx_item(self):
        row = self.tbl_tx.currentRow()
        items = self.config.get("tx_items", [])
        if row < 0 or row >= len(items):
            return
        dlg = TxRuleDialog(items[row], self)
        if dlg.exec() == QDialog.Accepted:
            was_en = bool(items[row].get("enabled"))
            items[row] = dlg.value()
            items[row]["enabled"] = was_en
            self._refresh_tx_table()
            self.tbl_tx.selectRow(row)
            self._save_config()

    def delete_tx_item(self):
        row = self.tbl_tx.currentRow()
        items = self.config.get("tx_items", [])
        if row < 0 or row >= len(items):
            return
        del items[row]
        self._tx_next_due.clear()
        self._tx_sent_counts.clear()
        self._refresh_tx_table()
        self._save_config()

    def send_selected_tx_item(self):
        row = self.tbl_tx.currentRow()
        items = self.config.get("tx_items", [])
        if row < 0 or row >= len(items):
            return
        self._send_tx_dict(items[row], row_idx=row)

    def stop_all_tx_loops(self):
        for item in self.config.get("tx_items", []):
            item["enabled"] = False
        self._tx_next_due.clear()
        self._refresh_tx_table()

    # ------------------------------------------------------------ 波形规则与通道
    def _refresh_rules_table(self):
        self.tbl_rules.blockSignals(True)
        self.tbl_rules.setRowCount(len(self._rules))
        for row, r in enumerate(self._rules):
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            chk.setCheckState(Qt.Checked if r.enabled else Qt.Unchecked)
            self.tbl_rules.setItem(row, 0, chk)
            dtype_label = DTYPE_SPECS.get(r.dtype, (r.dtype, ""))[0]
            vals = [
                "%03X" % r.can_id, r.name, str(r.start_byte),
                dtype_label, "%g" % r.scale, "%g" % r.offset,
            ]
            for idx, v in enumerate(vals, start=1):
                it = QTableWidgetItem(v)
                if idx == 1:
                    it.setFont(mono(9))
                self.tbl_rules.setItem(row, idx, it)
        self.tbl_rules.blockSignals(False)

    def _rule_item_toggled(self, item: QTableWidgetItem):
        if item.column() != 0:
            return
        row = item.row()
        if 0 <= row < len(self._rules):
            self._rules[row].enabled = item.checkState() == Qt.Checked
            self._save_config()

    def apply_signal_preset(self):
        name = self.cmb_preset.currentText()
        presets = builtin_signal_presets()
        if name in presets:
            self._rules = list(presets[name])
            self._refresh_rules_table()
            self._save_config()

    def add_signal_rule(self):
        dlg = SignalRuleDialog(parent=self)
        if dlg.exec() == QDialog.Accepted:
            self._rules.append(dlg.value())
            self._refresh_rules_table()
            self._save_config()

    def delete_signal_rule(self):
        row = self.tbl_rules.currentRow()
        if 0 <= row < len(self._rules):
            del self._rules[row]
            self._refresh_rules_table()
            self._save_config()

    def _toggle_demo(self, checked: bool):
        if checked:
            if self.backend is self.pcan_backend and self.pcan_backend.is_open():
                self.btn_demo.setChecked(False)
                QMessageBox.information(self, "模拟演示", "当前正在使用真实 PCAN 硬件通道，请先关闭后再开模拟演示。")
                return
            if self.backend is not self.virtual_backend or not self.virtual_backend.is_open():
                if not self.open_can(channel_override=VIRTUAL_CHANNEL_ID, silent=True):
                    self.btn_demo.setChecked(False)
                    return
            self.virtual_backend.set_demo_enabled(True)
        else:
            self.virtual_backend.set_demo_enabled(False)

    def _toggle_pause(self, checked: bool):
        self.wave.set_paused(checked)
        self.btn_pause.setText("继续绘制" if checked else "暂停绘制")

    def _auto_scale_changed(self, checked: bool):
        self.wave.auto_scale = checked
        self.wave.update()

    def _toggle_wave_focus(self, checked: bool):
        self.control_panel.setVisible(not checked)
        self.bottom_tabs.setVisible(not checked)
        self.btn_wave_focus.setText("恢复布局" if checked else "放大波形")
        if not checked:
            self.can_splitter.setSizes([480, 390])

    def _sync_channel_list(self):
        states = {
            self.lst_channels.item(i).data(Qt.UserRole):
            self.lst_channels.item(i).checkState() == Qt.Checked
            for i in range(self.lst_channels.count())
        }
        self.lst_channels.blockSignals(True)
        self.lst_channels.clear()
        for name in self.wave.channel_names():
            item = QListWidgetItem(name)
            item.setData(Qt.UserRole, name)
            item.setForeground(QColor(self.wave.channel_color(name)))
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if states.get(name, True) else Qt.Unchecked)
            self.lst_channels.addItem(item)
        self.lst_channels.blockSignals(False)
        self.lbl_samples.setText("%d 样本 / %d 通道" % (
            self.wave._sample_index, len(self.wave.channel_names())))

    def _channel_changed(self, item: QListWidgetItem):
        self.wave.set_channel_visible(str(item.data(Qt.UserRole)), item.checkState() == Qt.Checked)

    def choose_channel_color(self):
        item = self.lst_channels.currentItem()
        if item is None:
            return
        name = str(item.data(Qt.UserRole))
        selected = QColorDialog.getColor(
            QColor(self.wave.channel_color(name)), self, "选择 %s 的波形颜色" % name
        )
        if not selected.isValid():
            return
        self.wave.set_channel_color(name, selected.name())
        item.setForeground(selected)
        self._save_config()

    def reset_channel_colors(self):
        self.wave._colors.clear()
        for name in self.wave.channel_names():
            self.wave.channel_color(name)
        self._sync_channel_list()
        self.wave.update()
        self._save_config()

    def shutdown(self):
        self._save_config()
        self.close_can(silent=True)
