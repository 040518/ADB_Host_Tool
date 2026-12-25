"""Tool schemas shared by MCP, HTTP clients and the UI dispatcher."""


def text(description="", **extra):
    return dict(type="string", description=description, maxLength=65536, **extra)


def target():
    return text("目标文件系统或命令执行位置", enum=["windows", "ssh", "adb"])


def tool(name, description, properties=None, required=(), read_only=False):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties or {},
                            "required": list(required), "additionalProperties": False},
            "annotations": {"readOnlyHint": read_only, "destructiveHint": not read_only,
                            "openWorldHint": True}}


TOOLS = [
    tool("muxo_state", "读取 MUXO+ 的连接、设备和已保存 SSH 配置名称。", read_only=True),
    tool("muxo_result", "用 job_id 查询耗时操作的状态和结果，避免重复执行。",
         {"job_id": text()}, ("job_id",), True),
    tool("muxo_connect", "使用已保存在 MUXO+ 中的 SSH 配置连接，或选择在线 ADB 设备。",
         {"profile": text("muxo_state 返回的 SSH profile id"), "serial": text("ADB 序列号")}),
    tool("muxo_command", "在指定目标运行单条命令，返回退出码和输出。每次调用为独立 shell。",
         {"target": target(), "command": text("要执行的命令"),
          "timeout": {"type": "integer", "minimum": 1, "maximum": 30}}, ("target", "command")),
    tool("muxo_list_files", "列出指定路径的文件和目录。",
         {"target": target(), "path": text()}, ("target", "path"), True),
    tool("muxo_read_file", "读取最多 64 KiB，返回 base64 和 UTF-8 文本。",
         {"target": target(), "path": text()}, ("target", "path"), True),
    tool("muxo_write_file", "写入 UTF-8 文件，已有文件先备份为 .bak。",
         {"target": target(), "path": text(), "content": text()}, ("target", "path", "content")),
    tool("muxo_copy_files", "复制文件或目录，同名时备份旧文件或重命名新文件。",
         {"source": target(), "destination": target(),
          "paths": {"type": "array", "items": text(), "minItems": 1, "maxItems": 32},
          "directory": text(), "conflict": text(enum=["backup", "rename"])},
         ("source", "destination", "paths", "directory")),
    tool("muxo_terminal", "操作交互终端标签。send 发送一行命令，read 读取当前屏幕。编号来自 list/new。",
         {"action": text(enum=["list", "new", "send", "read", "close"]),
          "number": {"type": "integer", "minimum": 1}, "command": text()}, ("action",)),
    tool("muxo_serial", "操作串口助手，read 返回最近收到的数据和计数。发送支持文本和 HEX。",
         {"action": text(enum=["ports", "status", "open", "send", "read", "close"]),
          "port": text(), "baud": {"type": "integer", "minimum": 1, "maximum": 4000000},
          "data": text(), "format": text(enum=["text", "hex"])}, ("action",)),
    tool("muxo_camera", "控制当前摄像头预览或读取已显示的画面。start 使用界面选定的节点和分辨率。",
         {"action": text(enum=["status", "start", "stop", "snapshot"])}, ("action",)),
]


def validate_arguments(name, arguments):
    definition = next((entry for entry in TOOLS if entry["name"] == name), None)
    if definition is None:
        raise ValueError("未知工具：%s" % name)
    schema = definition["inputSchema"]
    if not isinstance(arguments, dict) or set(arguments) - set(schema["properties"]):
        raise ValueError("工具参数无效或包含未知字段")
    if set(schema["required"]) - set(arguments):
        raise ValueError("工具缺少必填参数")
    for key, value in arguments.items():
        spec = schema["properties"][key]
        kind = spec["type"]
        if kind == "string" and (not isinstance(value, str) or len(value) > spec["maxLength"] or "\x00" in value):
            raise ValueError("无效的字符串参数：%s" % key)
        if kind == "integer" and (type(value) is not int or value < spec["minimum"] or value > spec.get("maximum", 2147483647)):
            raise ValueError("无效的数值参数：%s" % key)
        if kind == "array" and (not isinstance(value, list) or not spec["minItems"] <= len(value) <= spec["maxItems"] or
                                any(not isinstance(item, str) or not item or len(item) > 4096 or "\x00" in item for item in value)):
            raise ValueError("无效的文件路径列表")
        if "enum" in spec and value not in spec["enum"]:
            raise ValueError("无效的选项：%s" % key)
    return arguments
