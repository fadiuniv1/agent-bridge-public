# MCP Integrations (Agent Bridge)

This folder holds example MCP server configs for Agent Bridge tool integrations.

## Playwright MCP (recommended)
Use the official Playwright MCP server to give the agent browser tools.

Example config (`mcp/playwright.mcp.json`):

```json
{
  "mcpServers": {
    "playwright": {
      "command": "npx",
      "args": ["-y", "@playwright/mcp@latest"]
    }
  }
}
```

Notes:
- Requires Node.js + npx.
- Run only in trusted environments; browser tools can act on pages.
- Prefer read-only smoke checks; confirm before destructive actions.
