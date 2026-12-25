"""HTTP/MCP contracts and real main-thread desktop tool dispatch."""
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.ai_server import ControlServer
from core.ai_tools import TOOLS


def request(url, data=None, token="x" * 40, **headers):
    headers = dict({"Authorization": "Bearer " + token, "Content-Type": "application/json"}, **headers)
    req = urllib.request.Request(url, json.dumps(data).encode() if data is not None else None, headers)
    try:
        response = urllib.request.urlopen(req, timeout=8)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        body = response.read()
        return response.status, json.loads(body) if body else None


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.server = ControlServer(0, "x" * 40, TOOLS, self.invoke, "test")
        self.server.start()
        self.url = "http://127.0.0.1:%d" % self.server.port

    def tearDown(self):
        self.server.stop()

    def invoke(self, name, args):
        self.calls.append((name, args))
        return {"accepted": True}

    def test_auth_origin_and_host_prevent_unauthorized_actions(self):
        for kwargs, expected in (({"token": "wrong"}, 401),
                                 ({"Origin": "https://example.com"}, 403),
                                 ({"Host": "example.com"}, 403)):
            status, _ = request(self.url + "/call", {"name": "muxo_command"}, **kwargs)
            self.assertEqual(status, expected)
        self.assertFalse(self.calls)

    def test_mcp_initialization_tools_call_and_notifications(self):
        def rpc(method, params):
            return request(self.url + "/mcp", {"jsonrpc": "2.0", "id": 1,
                                                "method": method, "params": params})
        status, body = rpc("initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["protocolVersion"], "2025-06-18")
        _, body = rpc("tools/list", {})
        self.assertEqual(body["result"]["tools"], TOOLS)
        _, body = rpc("tools/call", {"name": "muxo_state", "arguments": {}})
        self.assertFalse(body["result"]["isError"])
        self.assertEqual(self.calls, [("muxo_state", {})])
        status, _ = request(self.url + "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(status, 202)


class DesktopControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from ui import theme
        from ui.context import AppContext
        from ui.main_window import MainWindow
        self.tmp = tempfile.TemporaryDirectory(prefix="muxo-ai-test-")
        self.env = patch.dict(os.environ, {"APPDATA": self.tmp.name})
        self.env.start()
        self.ctx = AppContext(dict(theme.DEFAULT_SETTINGS, auto_refresh_sec=0, ai_port=0))
        self.window = MainWindow(self.ctx)
        self.control = self.window.ai_control
        self.control.start()
        self.url = "http://127.0.0.1:%d" % self.control.server.port
        self.token = self.ctx.settings["ai_token"]

    def tearDown(self):
        self.window.close()
        self.app.processEvents()
        self.env.stop()
        self.tmp.cleanup()

    def call(self, name, **arguments):
        result = []
        worker = threading.Thread(target=lambda: result.append(request(
            self.url + "/call", {"name": name, "arguments": arguments}, token=self.token)))
        worker.start()
        until = time.monotonic() + 12
        while worker.is_alive() and time.monotonic() < until:
            self.app.processEvents()
            time.sleep(.01)
        worker.join(.1)
        self.assertFalse(worker.is_alive())
        self.assertTrue(result)
        return result[0]

    def test_local_file_write_read_copy_and_backup(self):
        source = Path(self.tmp.name) / "文件.txt"
        source.write_text("old", encoding="utf-8")
        code, body = self.call("muxo_write_file", target="windows", path=str(source), content="new 中文")
        self.assertEqual(code, 200, body)
        self.assertEqual(source.read_text(encoding="utf-8"), "new 中文")
        self.assertEqual(Path(str(source) + ".bak").read_text(), "old")
        code, body = self.call("muxo_read_file", target="windows", path=str(source))
        self.assertEqual(base64.b64decode(body["result"]["base64"]), "new 中文".encode())
        dest = Path(self.tmp.name) / "dest"
        dest.mkdir()
        code, body = self.call("muxo_copy_files", source="windows", destination="windows",
                               paths=[str(source)], directory=str(dest))
        self.assertEqual(code, 200, body)
        self.assertEqual((dest / source.name).read_bytes(), source.read_bytes())
        code, body = self.call("muxo_list_files", target="windows", path=str(dest))
        self.assertEqual(body["result"]["entries"][0]["name"], source.name)

    def test_command_and_invalid_input(self):
        command = "Write-Output MUXO_AI_OK" if os.name == "nt" else "printf MUXO_AI_OK"
        code, body = self.call("muxo_command", target="windows", command=command)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["result"]["exit_code"], 0)
        self.assertIn("MUXO_AI_OK", body["result"]["output"])
        code, body = self.call("muxo_command", target="windows", command=command, timeout=True)
        self.assertEqual(code, 400)
        code, body = self.call("muxo_read_file", target="ssh", path="/tmp/file")
        self.assertEqual(code, 400)

    def test_state_omits_secrets_and_serial_read_uses_ui_buffer(self):
        profiles = [{"name": "test", "host": "test.invalid", "user": "tester", "password": "never-export"}]
        with patch("ui.ai_control.ssh_backend.load_config", return_value={"profiles": profiles}):
            code, body = self.call("muxo_state")
        self.assertEqual(code, 200, body)
        self.assertNotIn("never-export", json.dumps(body))
        page = self.window._ensure_page("serial")
        page.feed_received(b"1,2,3\n")
        code, body = self.call("muxo_serial", action="read")
        self.assertEqual(base64.b64decode(body["result"]["base64"]), b"1,2,3\n")
        self.assertEqual(body["result"]["rx_bytes"], 6)

    def test_long_command_returns_pollable_job(self):
        command = "Start-Sleep -Seconds 4; Write-Output DONE" if os.name == "nt" else "sleep 4; echo DONE"
        code, body = self.call("muxo_command", target="windows", command=command)
        self.assertEqual(code, 200, body)
        job_id = body["result"]["job_id"]
        self.assertEqual(body["result"]["status"], "running")
        until = time.monotonic() + 6
        while time.monotonic() < until:
            code, body = self.call("muxo_result", job_id=job_id)
            if body["result"]["status"] == "completed":
                break
            time.sleep(.05)
        self.assertEqual(body["result"]["status"], "completed")
        self.assertIn("DONE", body["result"]["result"]["output"])

    def test_camera_snapshot_encodes_current_frame_and_reports_missing_target(self):
        from PySide6.QtGui import QImage, QPixmap
        code, body = self.call("muxo_camera", action="start")
        self.assertEqual(code, 400, body)
        code, body = self.call("muxo_camera", action="snapshot")
        self.assertEqual(code, 400, body)
        page = self.window._ensure_page("shot")
        page._pixmap = QPixmap(64, 48)
        page._pixmap.fill("red")
        code, body = self.call("muxo_camera", action="snapshot")
        self.assertEqual(code, 200, body)
        image = QImage.fromData(base64.b64decode(body["result"]["image_base64"]))
        self.assertFalse(image.isNull())
        self.assertEqual(image.width() * 3, image.height() * 4)
        self.assertEqual(image.pixelColor(0, 0).name(), "#ff0000")

    def test_stop_cancels_queued_request_before_mutation(self):
        from ui.ai_control import Call
        target = Path(self.tmp.name) / "should-not-exist.txt"
        call = Call("muxo_write_file", {"target": "windows", "path": str(target), "content": "test"})
        self.control.pending.add(call)
        self.control.requested.emit(call)
        self.control.stop()
        self.app.processEvents()
        self.assertTrue(call.event.is_set())
        self.assertIsNotNone(call.error)
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
