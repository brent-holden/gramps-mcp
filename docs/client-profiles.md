# Client profiles

Client profiles control the **tool surface**. They are not connection profiles: `profiles.json` still controls Gramps credentials and API URLs.

Selection precedence: explicit `build_server(toolsets=...)` / `GRAMPS_MCP_TOOLSETS`, then `build_server(client_profile=...)` / `--client-profile`, then `GRAMPS_MCP_CLIENT_PROFILE`, then `CLAUDECODE=1`, then `generic`.

| Profile | Base toolsets | Read-only | With writes | With writes + admin |
|---|---|---:|---:|---:|
| `generic` | essential | 24 | 75 | 93 |
| `claude-desktop` | essential | 24 | 75 | 93 |
| `claude-code` | essential, research | 73 | 124 | 142 |
| `hermes` | essential, monitor, research | 84 | 135 | 153 |
| `legacy` | all | 129 | 177 | 192 |

Read-only counts include the two always-on discovery tools. Profile-derived selections automatically add `writes` when `GRAMPS_MCP_ENABLE_WRITES=true`, and `admin` when both gates are true. Explicit `GRAMPS_MCP_TOOLSETS` never auto-expands.

## Configuration snippets

### Generic MCP client

The small read-only essential surface. Write and admin tools are added automatically when their gates are enabled.

```text
# Environment for any MCP client
GRAMPS_MCP_CLIENT_PROFILE=generic
```

### Claude Desktop

The essential read-only surface for Claude Desktop and MCPB. Set GRAMPS_MCP_TOOLSETS=all to restore the previous full surface.

```text
{
  "mcpServers": {
    "gramps": {
      "command": "/absolute/path/to/gramps-mcp/.venv/bin/gramps-mcp",
      "env": {
        "GRAMPS_MCP_CONFIG": "/absolute/path/to/gramps.env",
        "GRAMPS_MCP_CLIENT_PROFILE": "claude-desktop"
      }
    }
  }
}
```

### Claude Code

Essential plus research tools for Claude Code. Auto-selected when CLAUDECODE=1 unless an explicit toolset or profile wins.

```text
claude mcp add --scope user gramps -- /path/to/gramps-mcp/.venv/bin/gramps-mcp
# Optional pin (CLAUDECODE=1 auto-selects claude-code):
claude mcp add --scope user gramps --env GRAMPS_MCP_CLIENT_PROFILE=claude-code -- /path/to/gramps-mcp/.venv/bin/gramps-mcp
```

### Hermes Agent

Essential, research, and monitoring tools for Hermes, including local change subscriptions.

```text
mcp_servers:
  gramps:
    command: "/path/to/gramps-mcp/.venv/bin/gramps-mcp"
    env:
      GRAMPS_MCP_CONFIG: "/path/to/gramps.env"
      GRAMPS_MCP_CLIENT_PROFILE: hermes
    enabled: true
    timeout: 30
```

### Legacy full surface

Every tool category, matching the pre-essential default. Use this to restore the old read-only surface without listing individual toolsets.

```text
# Restore the pre-essential full surface
GRAMPS_MCP_CLIENT_PROFILE=legacy
# or: GRAMPS_MCP_TOOLSETS=all
```
