"""Main-thread tool dispatch and the local AI connection dialog."""
from __future__ import annotations

import base64
import json
import os
import posixpath
import re
import secrets
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice, QObject, Qt, Signal, Slot
from PySide6.QtSerialPort import QSerialPortInfo
from PySide6.QtWidgets import (QCheckBox, QDialog, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QMessageBox, QPlainTextEdit, QPushButton,
                               QSpinBox, QVBoxLayout)
from PySide6.QtGui import QGuiApplication

from core import adb_backend as ab, ssh_backend
from core.ai_server import ControlServer
from core.ai_tools import TOOLS, validate_arguments
from core.file_transfer import FileEndpoint, endpoint_for, transfer_paths
from ui import theme


@dataclass(eq=False)
class Call:
    name: str
    arguments: dict
    event: threading.Event = field(default_factory=threading.Event)
    result: object = None
    error: object = None
    identifier: str = field(default_factory=lambda: uuid.uuid4().hex)

    def finish(self, result=None, error=None):
        self.result, self.error = result, error
        self.event.set()


class AiControl(QObject):
    requested = Signal(object)

    def __init__(self, ctx, window):
        super().__init__(window)
        self.ctx, self.window = ctx, window
        self.server = None
        self.pending = set()
        self.jobs = {}
        self.active = None
        self.lock = threading.Lock()
        self.requested.connect(self.dispatch, Qt.QueuedConnection)

    def start(self):
        if self.server is not None:
            return
        token = self.ctx.settings.get("ai_token") or secrets.token_urlsafe(32)
        port = int(self.ctx.settings.get("ai_port", 48761))
        server = ControlServer(port, token, TOOLS, self.invoke, theme.APP_VERSION)
        self.ctx.settings["ai_token"] = token
        self.server = server
        server.start()
        self.ctx.log("AI 接口已开启：http://127.0.0.1:%d/mcp" % server.port, "ok")

    def start_saved(self):
        if self.ctx.settings.get("ai_enabled", False):
            try:
                self.start()
            except Exception as exc:
                self.ctx.log("AI 接口启动失败：%s" % exc, "error")

    def stop(self):
        server, self.server = self.server, None
        with self.lock:
            for call in self.pending:
                call.finish(error=RuntimeError("AI 接口已关闭"))
            self.pending.clear()
        if server is not None:
            server.stop()
            self.ctx.log("AI 接口已关闭")

    def invoke(self, name, arguments):
        validate_arguments(name, arguments)
        call = Call(name, arguments)
        with self.lock:
            if self.server is None:
                raise RuntimeError("AI 接口未开启")
            if name != "muxo_result" and len(self.jobs) >= 128:
                oldest = next((key for key, entry in self.jobs.items() if entry.event.is_set()), None)
                if oldest is None:
                    raise RuntimeError("等待中的请求过多，请稍后再试")
                del self.jobs[oldest]
            if name != "muxo_result":
                self.jobs[call.identifier] = call
            self.pending.add(call)
        self.requested.emit(call)
        try:
            if not call.event.wait(3):
                if name == "muxo_result":
                    raise TimeoutError("等待任务状态超时，请稍后再查询")
                return {"job_id": call.identifier, "status": "running",
                        "next": "调用 muxo_result 查询结果，请勿重复执行同一操作"}
            if call.error is not None:
                raise RuntimeError(str(call.error))
            return call.result
        finally:
            with self.lock:
                if call.event.is_set():
                    self.pending.discard(call)

    def completed(self, call, result=None, error=None):
        if self.active is call:
            self.active = None
        self.ctx.log("AI %s %s" % (call.name, "失败：" + str(error) if error else "完成"),
                     "error" if error else "info")
        call.finish(result, error)
        with self.lock:
            self.pending.discard(call)

    @Slot(object)
    def dispatch(self, call):
        if call.event.is_set():
            return
        if self.server is None:
            self.completed(call, error=RuntimeError("AI 接口已关闭"))
            return
        if self.active is not None and call.name not in ("muxo_state", "muxo_result"):
            self.completed(call, error=RuntimeError("上一项 AI 操作尚未完成，请稍后再试"))
            return
        try:
            self.ctx.log("AI 请求 %s" % call.name)
            if call.name == "muxo_connect":
                self.connect_target(call)
                return
            handler = getattr(self, call.name)
            result = handler(**call.arguments)
            if callable(result):
                self.active = call
                self.ctx.run_async(result, lambda value, error: self.completed(call, value, error))
            else:
                self.completed(call, result)
        except Exception as exc:
            self.completed(call, error=exc)

    @staticmethod
    def profile_id(profile):
        return "%s@%s:%s" % (profile.get("user", ""), profile.get("host", ""), profile.get("port", 22))

    def muxo_state(self):
        remote = self.ctx.remote
        return {"version": theme.APP_VERSION,
                "ssh": {"host": remote.host, "user": remote.user} if remote else None,
                "selected_adb": self.ctx.current.serial if self.ctx.current else None,
                "devices": [{"serial": dev.serial, "state": dev.state} for dev in self.ctx.devices],
                "profiles": [{"id": self.profile_id(p), "name": p.get("name", "")}
                             for p in ssh_backend.load_config().get("profiles", [])],
                "page": self.window._current_page,
                "busy": self.active.name if self.active else None,
                "active_job": self.active.identifier if self.active else None}

    def muxo_result(self, job_id):
        with self.lock:
            call = self.jobs.get(job_id)
        if call is None:
            raise ValueError("任务不存在或已过期")
        if not call.event.is_set():
            return {"job_id": job_id, "status": "running"}
        if call.error is not None:
            return {"job_id": job_id, "status": "failed", "error": str(call.error)}
        return {"job_id": job_id, "status": "completed", "result": call.result}

    def connect_target(self, call):
        profile, serial = call.arguments.get("profile"), call.arguments.get("serial")
        if bool(profile) == bool(serial):
            raise ValueError("请指定一个 profile 或 serial")
        if serial:
            device = next((d for d in self.ctx.devices if d.serial == serial and d.usable), None)
            if device is None:
                raise ValueError("ADB 设备未在线，请先在界面刷新设备列表")
            self.ctx.select_device(device)
            self.completed(call, self.muxo_state())
            return
        matches = [p for p in ssh_backend.load_config().get("profiles", []) if self.profile_id(p) == profile]
        if len(matches) != 1:
            raise ValueError("未找到唯一的已保存 SSH 配置，请使用 muxo_state 返回的 profile id")
        self.active = call
        self.ctx.connect_remote(matches[0], lambda ok, value: self.completed(
            call, self.muxo_state() if ok else None, None if ok else value))

    def endpoint(self, target, path=None):
        endpoint = endpoint_for(self.ctx, target)
        endpoint.require()
        if path is not None and not (os.path.isabs(path) if target == "windows" else path.startswith("/")):
            raise ValueError("请使用目标文件系统的绝对路径")
        return endpoint

    def muxo_command(self, target, command, timeout=15):
        if not command.strip():
            raise ValueError("命令不能为空")
        endpoint = self.endpoint(target)

        def work():
            if target == "windows":
                args = (["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                         "[Console]::OutputEncoding=[Text.UTF8Encoding]::new(); " + command]
                        if os.name == "nt" else ["/bin/sh", "-c", command])
                try:
                    proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                          timeout=timeout, **ab.popen_kwargs())
                    code, output = proc.returncode, proc.stdout.decode("utf-8", "replace")
                except subprocess.TimeoutExpired:
                    code, output = 124, "命令超时"
            elif target == "ssh":
                code, output = endpoint.remote.exec(command, timeout=timeout)
            elif endpoint.remote:
                code, output = endpoint.remote.adb(["-s", endpoint.serial, "shell", command], timeout=timeout)
            else:
                code, output = endpoint.adb.run(["shell", command], serial=endpoint.serial, timeout=timeout)
            return {"exit_code": code, "output": output[-65536:], "truncated": len(output) > 65536}
        return work

    def muxo_list_files(self, target, path):
        endpoint = self.endpoint(target, path)

        def work():
            if target == "windows":
                with os.scandir(path) as entries:
                    rows = [{"name": e.name, "directory": e.is_dir()} for e in entries]
            elif target == "ssh":
                ok, entries, error = endpoint.remote.list_dir(path)
                if not ok:
                    raise RuntimeError(error)
                rows = [{"name": e[0], "directory": e[1], "size": e[2]} for e in entries]
            else:
                entries = ab.parse_remote_listing(endpoint.command("ls -la %s" % ab.quote(path), timeout=25))
                rows = [{"name": e[0], "directory": e[1], "size": e[2]} for e in entries]
            return {"path": path, "entries": rows[:500], "truncated": len(rows) > 500}
        return work

    def muxo_read_file(self, target, path):
        endpoint = self.endpoint(target, path)

        def work():
            if target == "windows":
                data = Path(path).read_bytes() if os.path.getsize(path) <= 65536 else None
            elif target == "ssh" and endpoint.remote.backend == "paramiko":
                with endpoint.remote.client.open_sftp() as sftp:
                    with sftp.open(path, "rb") as handle:
                        data = handle.read(65537)
            else:
                encoded = endpoint.command("test -f {p} && head -c 65537 {p} | base64".format(p=ab.quote(path)), timeout=25)
                data = base64.b64decode("".join(encoded.split()), validate=True)
            if data is None or len(data) > 65536:
                raise ValueError("文件超过 64 KiB，请通过文件传输获取")
            return {"base64": base64.b64encode(data).decode(), "text": data.decode("utf-8", "replace"),
                    "bytes": len(data)}
        return work

    def muxo_write_file(self, target, path, content):
        endpoint = self.endpoint(target, path)
        pathmod = os.path if target == "windows" else posixpath
        directory, name = pathmod.split(path)
        if not name or name in (".", ".."):
            raise ValueError("请指定完整文件路径")

        def work():
            with tempfile.TemporaryDirectory(prefix="muxo-ai-write-") as temp:
                local = Path(temp) / name
                local.write_text(content, encoding="utf-8")
                copied = transfer_paths(FileEndpoint("windows"), endpoint, [str(local)], directory, "backup")
            return {"written": copied}
        return work

    def muxo_copy_files(self, source, destination, paths, directory, conflict="rename"):
        src, dst = self.endpoint(source), self.endpoint(destination, directory)
        for path in paths:
            self.endpoint(source, path)
        return lambda: {"copied": transfer_paths(src, dst, paths, directory, conflict)}

    def muxo_terminal(self, action, number=None, command=None):
        page = self.window._ensure_page("terminal")
        if action == "list":
            return [{"number": p.number, "state": p.state_text} for p in page.panes()]
        if action == "new":
            if self.ctx.resolve_target(page.cmb_target.currentData()) is None:
                raise RuntimeError("请先连接 SSH 或 ADB")
            pane = page.new_terminal()
            self.window._switch_page("terminal")
            return {"number": pane.number, "state": pane.state_text}
        pane = next((p for p in page.panes() if p.number == number), None)
        if pane is None:
            raise ValueError("请指定已存在的终端 number")
        if action == "close":
            page.close_terminal(page.tabs.indexOf(pane))
            return {"closed": number}
        if pane.session is None or not pane.session.alive:
            raise RuntimeError("该终端尚未连接，请稍后读取状态")
        if action == "send":
            if command is None:
                raise ValueError("缺少 command")
            pane.session.send_line(command)
            return {"sent": True, "number": number}
        lines = pane.session.snapshot_lines() or []
        return {"number": number, "text": "\n".join(line for line, _style in lines)[-65536:]}

    def muxo_serial(self, action, port=None, baud=115200, data="", format="text"):
        if action == "ports":
            return [{"port": info.portName(), "description": info.description()}
                    for info in QSerialPortInfo.availablePorts()]
        page = self.window._ensure_page("serial")
        if action == "open":
            if page.serial.isOpen():
                raise RuntimeError("串口已打开，请先关闭后重新配置")
            page.refresh_ports()
            index = page.cmb_port.findData(port)
            if index < 0:
                raise ValueError("串口未找到")
            page.cmb_port.setCurrentIndex(index)
            page.cmb_baud.setCurrentText(str(baud))
            if not page.open_serial(silent=True):
                error = page.serial.errorString()
                page.close_serial(True)
                raise RuntimeError(error)
        elif action == "close":
            page.close_serial(True)
        elif action == "send":
            if not page.serial.isOpen():
                raise RuntimeError("串口未打开")
            payload = bytes.fromhex(data) if format == "hex" else data.encode("utf-8")
            if not page._write(payload, silent=True):
                raise RuntimeError("串口发送失败：" + page.serial.errorString())
        result = {"open": page.serial.isOpen(), "state": page.lbl_state.text(),
                  "rx_bytes": page.rx_bytes, "tx_bytes": page.tx_bytes}
        if action == "read":
            received = bytes(page.raw_history[-16384:])
            result.update(base64=base64.b64encode(received).decode(), text=received.decode("utf-8", "replace"))
        return result

    def muxo_camera(self, action):
        page = self.window._ensure_page("shot")
        if action == "start":
            if self.ctx.resolve_target(page.cmb_target.currentData()) is None:
                raise RuntimeError("请先连接 SSH 或 ADB")
            if not re.fullmatch(r"/dev/video\d+", page.cmb_camera.currentText()):
                raise ValueError("摄像头节点无效，请先在界面选择节点")
            self.window._switch_page("shot")
            page.cmb_mode.setCurrentIndex(1)
            page.start_preview()
        elif action == "stop":
            page.stop_preview()
        elif action == "snapshot":
            if page._pixmap is None or page._pixmap.isNull():
                raise RuntimeError("还没有可用画面，请先开始预览")
            image = page._pixmap.scaled(1280, 1280, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            buffer = QBuffer()
            buffer.open(QIODevice.WriteOnly)
            image.save(buffer, "PNG")
            return {"image_base64": bytes(buffer.data().toBase64()).decode(), "mime_type": "image/png"}
        return {"active": page._preview_active, "status": page.lbl_info.text()}

    def show_dialog(self):
        dialog = QDialog(self.window)
        dialog.setWindowTitle("AI 接口 · MCP / HTTP")
        dialog.resize(700, 500)
        layout = QVBoxLayout(dialog)
        description = QLabel("开启后，持有访问密钥的本机 AI 客户端可操作 MUXO+ 的设备、命令、文件、终端、串口和摄像头。")
        description.setWordWrap(True)
        layout.addWidget(description)
        form = QFormLayout()
        enabled = QCheckBox("开启本机 AI 控制")
        enabled.setChecked(self.server is not None)
        port = QSpinBox()
        port.setRange(1024, 65535)
        port.setValue(self.server.port if self.server else int(self.ctx.settings.get("ai_port", 48761)))
        token = QLineEdit(self.ctx.settings.get("ai_token", ""))
        token.setReadOnly(True)
        token.setEchoMode(QLineEdit.Password)
        form.addRow("接口", enabled)
        form.addRow("端口", port)
        form.addRow("访问密钥", token)
        layout.addLayout(form)
        instructions = QPlainTextEdit()
        instructions.setReadOnly(True)
        layout.addWidget(instructions)

        def refresh():
            token.setText(self.ctx.settings.get("ai_token", ""))
            url = "http://127.0.0.1:%d" % (self.server.port if self.server else port.value())
            copy_button.setEnabled(self.server is not None)
            config = ('[mcp_servers.muxo]\nurl = "%s/mcp"\nhttp_headers = { Authorization = "Bearer %s" }\n'
                      'tool_timeout_sec = 70\n' % (url, token.text()))
            instructions.setPlainText(
                ("接口已开启\n" if self.server else "接口已关闭\n") + url + "/mcp\n\n"
                "Codex 或其他 MCP 客户端可使用下面的配置。DeepSeek 智能体可连接同一 MCP 地址。\n\n"
                + config + "\nHTTP 客户端使用 GET /tools 获取工具定义，POST /call 调用工具。"
                "请求需携带 Authorization: Bearer <访问密钥>。\n"
                'POST /call 示例\n{"name":"muxo_state","arguments":{}}')
            return config

        buttons = QHBoxLayout()
        apply_button = QPushButton("应用")
        copy_button = QPushButton("复制 MCP 配置")
        close_button = QPushButton("关闭")

        def apply():
            try:
                if self.server is not None and (not enabled.isChecked() or port.value() != self.server.port):
                    self.stop()
                self.ctx.settings["ai_port"] = port.value()
                if enabled.isChecked():
                    self.start()
                self.ctx.settings["ai_enabled"] = enabled.isChecked()
                ok, message = theme.save_settings(self.ctx.settings)
                if not ok:
                    raise RuntimeError(message)
            except Exception as exc:
                self.ctx.settings["ai_enabled"] = self.server is not None
                QMessageBox.warning(dialog, "AI 接口", str(exc))
            enabled.setChecked(self.server is not None)
            refresh()

        apply_button.clicked.connect(apply)
        copy_button.clicked.connect(lambda: QGuiApplication.clipboard().setText(refresh()))
        close_button.clicked.connect(dialog.accept)
        for button in (apply_button, copy_button, close_button):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        refresh()
        dialog.exec()
