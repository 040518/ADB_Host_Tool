# MUXO+ AI 接口

MUXO+ 提供本机 MCP 和 HTTP 接口，供 Codex、DeepSeek 智能体及其他工具调用客户端操作软件。

## 开启接口

1. 启动 MUXO+，打开菜单中的「AI → AI 接口」。
2. 勾选「开启本机 AI 控制」，点击「应用」。默认地址为 `http://127.0.0.1:48761/mcp`。
3. 点击「复制 MCP 配置」，将内容添加到客户端的 MCP 配置中。访问密钥在本机生成。

接口启用后，持有密钥的客户端可以执行命令和写入文件。菜单内可随时关闭接口。每次请求与执行结果会记录在 MUXO+ 日志中。

## Codex

将界面复制的配置添加到用户 `~/.codex/config.toml`，然后让客户端重新加载 MCP 配置。

```toml
[mcp_servers.muxo]
url = "http://127.0.0.1:48761/mcp"
http_headers = { Authorization = "Bearer <从 MUXO+ 获取的访问密钥>" }
tool_timeout_sec = 70
```

可以让 AI「先查看 MUXO+ 的连接状态，再列出 SSH 目标的 /tmp 目录」。用 `muxo_state` 返回的 profile id 选择软件中已经保存的 SSH 连接。

## 工具

| 工具 | 操作 |
| --- | --- |
| `muxo_state` | 查询连接、在线设备和已保存 SSH 配置的名称与标识 |
| `muxo_result` | 查询耗时操作的状态及结果 |
| `muxo_connect` | 使用已保存的 SSH 配置，或选择在线 ADB 设备 |
| `muxo_command` | 在 Windows、SSH 或 ADB 目标执行命令，最长 30 秒 |
| `muxo_list_files` | 列目录，最多返回 500 项 |
| `muxo_read_file` | 读取文件，最多 64 KiB，返回 base64 和 UTF-8 文本 |
| `muxo_write_file` | 写入 UTF-8 文件，已有目标先备份为 .bak |
| `muxo_copy_files` | 复制文件及目录，支持备份和自动重命名 |
| `muxo_terminal` | 列出、新建、关闭终端标签，发送命令和读取当前屏幕 |
| `muxo_serial` | 枚举、打开和关闭串口，收发文本和 HEX |
| `muxo_camera` | 启停预览，获取当前画面 |

文件路径使用目标文件系统的绝对路径。终端工具沿用界面选择的 SSH / ADB 目标。新建终端与摄像头启动会返回当前状态，之后可再次读取状态或结果。

耗时操作会返回 `job_id`，使用 `muxo_result` 查询该任务。客户端无需重新提交文件传输或命令。接口保留最近 128 个任务结果，关闭软件后记录释放。

## DeepSeek 与 HTTP 客户端

支持 MCP 的智能体客户端可以连接同一 MCP 地址。通过 DeepSeek API 自行构建工具调用流程时，客户端先取工具定义，再把模型返回的工具名称与参数发送给 MUXO+。

- `GET /tools` 返回 MCP 工具定义。
- `POST /call` 执行工具，JSON 包含 `name` 和 `arguments`。
- 每个请求携带 `Authorization: Bearer <访问密钥>`。

下面的 Python 示例使用标准库。先设置本机 `MUXO_TOKEN` 环境变量。

```python
import json
import os
import urllib.request

base = "http://127.0.0.1:48761"
headers = {"Authorization": "Bearer " + os.environ["MUXO_TOKEN"],
           "Content-Type": "application/json"}

def fetch(path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(base + path, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=70) as response:
        return json.load(response)

tools = fetch("/tools")["tools"]
function_tools = [{"type": "function", "function": {
    "name": tool["name"], "description": tool["description"],
    "parameters": tool["inputSchema"]}} for tool in tools]

print(fetch("/call", {"name": "muxo_state", "arguments": {}}))
```

模型工具调用时，将 `function.name` 和解析后的 `function.arguments` 转发到 `/call`，再把执行结果作为工具结果交回模型。模型连接、API Key 和对话流程由客户端管理。

MCP 使用 Streamable HTTP 的 JSON 响应模式，支持初始化、工具枚举和工具调用。参考 [Codex MCP 文档](https://developers.openai.com/codex/mcp/) 和 [MCP 传输规范](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports)。
