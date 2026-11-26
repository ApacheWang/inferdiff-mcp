# inferdiff-mcp

Check the streaming contract of an OpenAI-compatible endpoint from an MCP client. `inferdiff-mcp` uses UTF-8 stdio and supports MCP `2024-11-05` and `2025-03-26`. It runs on Python 3.11+ with `inferdiff` as its only runtime dependency.

在 MCP 客户端中检查 OpenAI 兼容接口的流式响应协议。服务通过 UTF-8 标准输入输出通信，支持 MCP `2024-11-05` 和 `2025-03-26`，需要 Python 3.11+，唯一的运行时依赖是 `inferdiff`。

## Quickstart / 快速开始

From this checkout, install into the Python environment your MCP client will use. 在项目目录中执行以下命令，安装到 MCP 客户端将使用的 Python 环境。

```sh
python -m pip install .
inferdiff-mcp --version
```

The server works with `inferdiff` 0.1.1. To use a local `inferdiff-v02` checkout, set `PYTHONPATH` in the MCP server's environment to its `src` directory. Optional features are detected at runtime.

服务兼容 `inferdiff` 0.1.1。使用本地 `inferdiff-v02` 时，把其 `src` 目录加到 MCP 服务进程的 `PYTHONPATH`。服务启动后会根据可用功能运行。

## Client setup / 客户端配置

Copy the matching JSON into your client's config, or merge the `inferdiff-mcp` entry into the existing `mcpServers` object. Reload the client or its MCP servers. If the client cannot find the command, use the absolute path to the installed `inferdiff-mcp` executable (`inferdiff-mcp.exe` on Windows).

复制对应的 JSON 到客户端配置文件，已有 `mcpServers` 时只合并 `inferdiff-mcp` 一项。保存后重新加载客户端或 MCP 服务。如果客户端找不到命令，请填写已安装的可执行文件的绝对路径（Windows 上为 `inferdiff-mcp.exe`）。

### Claude Desktop, Windsurf, Cline, Antigravity

```json
{
  "mcpServers": {
    "inferdiff-mcp": {
      "command": "inferdiff-mcp",
      "args": []
    }
  }
}
```

| Client / 客户端 | Configuration / 配置入口 |
| --- | --- |
| Claude Desktop | **Settings → Developer → Edit Config**. Windows `%APPDATA%\Claude\claude_desktop_config.json`, macOS `~/Library/Application Support/Claude/claude_desktop_config.json`. [Guide](https://modelcontextprotocol.io/docs/develop/connect-local-servers) |
| Windsurf | Open the Cascade MCP configuration or edit `~/.codeium/windsurf/mcp_config.json`. 在 Cascade 中打开 MCP 配置。 [文档](https://docs.windsurf.com/zh/windsurf/cascade/mcp) |
| Cline | **MCP Servers → Configure → Configure MCP Servers** opens `cline_mcp_settings.json`. [Guide](https://docs.cline.bot/mcp/mcp-overview) |
| Antigravity | **MCP Servers → Manage MCP Servers → View raw config**. Global `~/.gemini/config/mcp_config.json` or workspace `.agents/mcp_config.json`. [Guide](https://antigravity.google/docs/mcp) |

### Claude Code, Cursor

```json
{
  "mcpServers": {
    "inferdiff-mcp": {
      "type": "stdio",
      "command": "inferdiff-mcp",
      "args": []
    }
  }
}
```

| Client / 客户端 | Configuration / 配置入口 |
| --- | --- |
| Claude Code | Project root `.mcp.json`. Use `/mcp` to check the connection. 项目根目录下的 `.mcp.json`，通过 `/mcp` 查看连接状态。 [Guide](https://code.claude.com/docs/en/mcp) |
| Cursor | Workspace `.cursor/mcp.json` or global `~/.cursor/mcp.json`. [Guide](https://cursor.com/docs/mcp) |

You can also register the server from the Claude Code terminal. 也可以用 Claude Code 命令行注册。

```sh
claude mcp add --transport stdio inferdiff-mcp -- inferdiff-mcp
```

## Run a check / 运行检查

Try this in your client with an OpenAI-compatible local server and a model it serves. 本地启动 OpenAI 兼容服务后，将下面的地址和模型换成实际值，再在客户端中试用。

> Run `doctor_endpoint` for `http://127.0.0.1:8000/v1/chat/completions`, model `my-model`, profile `quick`. Summarize the grade, P0 breaches, and time to first token.

> 用 `doctor_endpoint` 检查 `http://127.0.0.1:8000/v1/chat/completions`，模型为 `my-model`，使用 `quick` 配置。汇报等级、P0 问题和首 token 延迟。

For authenticated endpoints, pass the credential's environment variable name as `api_key_env`, for example `INFERDIFF_ENDPOINT_KEY`. If the client passes through your environment, set the variable before launching the client. If it filters inherited variables, configure the variable under `env` in the MCP server entry in your private client config. Share only the variable name in chat.

如果接口需要鉴权，请把密钥的环境变量名（例如 `INFERDIFF_ENDPOINT_KEY`）作为 `api_key_env` 传入。若客户端会将环境变量传给服务，请在启动客户端之前设置。若客户端会过滤环境变量，请在私有配置的服务条目中通过 `env` 设置。聊天中只提供变量名。

Cursor and Windsurf can forward an existing environment variable using `"env": {"INFERDIFF_ENDPOINT_KEY": "${env:INFERDIFF_ENDPOINT_KEY}"}` in the server entry. Claude Code uses `${INFERDIFF_ENDPOINT_KEY}` for the value. Cursor 和 Windsurf 可用前面的写法从客户端环境读取密钥，Claude Code 的引用语法为 `${INFERDIFF_ENDPOINT_KEY}`。 [Cursor](https://cursor.com/docs/mcp) · [Windsurf](https://docs.windsurf.com/zh/windsurf/cascade/mcp) · [Claude Code](https://code.claude.com/docs/en/mcp)

| Tool / 工具 | What it returns / 返回内容 |
| --- | --- |
| `doctor_endpoint` | Wire Health Grade, checks, P0 breaches, and timing. Supports `quick`, `full`, and `relay`. Set `report_path` to an `.html` file to save the report. / 协议健康等级、检查明细、P0 问题和耗时。可用 `report_path` 将报告保存为 `.html` 文件。 |
| `compare_endpoints` | Structured JSON and a Markdown table comparing model and fingerprint changes, finish reasons, the TTFT ratio (B ÷ A), and breaches. Pass `url_a` and `url_b`. Supply `model` to request the same model from both. / 提供 JSON 和 Markdown 对照表，展示模型与指纹变化、结束原因、首 token 延迟比（B ÷ A）和协议问题。 |
| `audit_trace_file` | Offline P0/P1 findings and frame statistics for a local `.trace.jsonl` at `trace_path`. / 离线分析 `trace_path` 指向的本地追踪文件，返回 P0/P1 问题和帧统计。 |
| `export_issue_report` | Redacted GitHub Issue or support ticket repro block of at most 25 lines from `trace_path`. / 根据本地追踪文件生成最多 25 行的脱敏复现说明。 |

Clients with MCP prompt support can also load `verify_streaming_contract`. 支持 MCP 提示词的客户端也可加载 `verify_streaming_contract`。

For a comparison with separate credentials, use `api_key_env_a` and `api_key_env_b`. 两个对比接口使用不同密钥时，可分别设置 `api_key_env_a` 和 `api_key_env_b`。

Private and loopback endpoints are enabled by default for local development. Add `"--no-allow-private-urls"` to `args` to restrict checks to public endpoints. `"--timeout", "30"` sets the per-request network timeout in seconds (default 30).

默认允许访问私网和回环地址，便于本地调试。在 `args` 中加入 `"--no-allow-private-urls"` 可限制为公网接口。`"--timeout", "30"` 设置每次请求的网络超时，默认 30 秒。

## Tests / 测试

```sh
python -W error -m unittest discover -s tests -v
```

To test without installing, add this repository's `src` and your local inferdiff checkout's `src` to `PYTHONPATH`. Use `;` to join them on Windows or `:` on Linux.

如需直接从源码测试，把本项目与本地 inferdiff 项目的 `src` 都加入 `PYTHONPATH`。Windows 用 `;` 分隔，Linux 用 `:` 分隔。
