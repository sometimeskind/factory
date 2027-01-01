# The room's own MCP servers, added by room-entry to the mcp.json the channel's configure wrote.
# Both run over stdio inside the session container. Arguments:
#   $grafana_url       Grafana's URL
#   $room              the room's name, ROOM_ID
#   $board_token_file  the file room-entry wrote the board's session token to
#
# Grafana's (homelab#3998): these are the flags of homelab's ucore/grafana-mcp.sh, keep them in step.
# The board's (homelab#4035): the launcher pilot's sessions use, in room mode. Its session tier only,
# as room-<room>: a static token, never an OIDC login, so a room never holds the operator tier.
.mcpServers.grafana = {
  command: "/usr/local/bin/mcp-grafana",
  args: ["-t", "stdio", "--disable-write",
    "--disable-incident", "--disable-oncall", "--disable-sift", "--disable-asserts",
    "--disable-pyroscope", "--disable-assistant", "--disable-agento11y",
    "--disable-athena", "--disable-clickhouse", "--disable-cloudwatch",
    "--disable-elasticsearch", "--disable-graphite", "--disable-influxdb",
    "--disable-quickwit", "--disable-snowflake", "--disable-provisioning",
    "--disable-snapshot", "--disable-rendering", "--disable-admin", "--disable-proxied"],
  env: {GRAFANA_URL: $grafana_url}}
| .mcpServers["factory-board"] = {
  command: "/usr/local/bin/factory-board-mcp",
  args: [],
  env: {ROOM_ID: $room,
        FACTORY_BOARD_TOKEN_FILE: $board_token_file,
        MCP_HTTP_STDIO_BIN: "/usr/local/bin/mcp-http-stdio"}}
