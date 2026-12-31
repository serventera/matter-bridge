# matter-bridge

A small two-way bridge between **Slack** and a self-hosted **Mattermost**.

- Slack side: **Socket Mode** (no public URL / inbound port needed)
- Mattermost side: REST API + websocket with a bot token
- Bridges text messages and threads, for one or more channel pairs

Why not [Matterbridge](https://github.com/42wim/matterbridge)? Its Slack connector uses the RTM API,
which new Slack apps cannot use (`not_allowed_token_type`).

## Setup

### 1. Slack app
1. https://api.slack.com/apps → **Create New App** → **From a manifest** → JSON tab → paste `slack-app-manifest.json`.
2. **Install to Workspace**, copy the **Bot User OAuth Token** (`xoxb-…`).
3. **Basic Information → App-Level Tokens** → generate one with scope `connections:write` (`xapp-…`).
4. In each Slack channel to bridge (public channels only): `/invite @mattermost-bridge`.

### 2. Mattermost bot
1. **Integrations → Bot Accounts → Add Bot Account** (system admin). Role *Member*; `post:all` / `post:channels` can stay off.
2. Copy the token. Add the bot to the team and to each channel (`/invite @<bot>`).

### 3. Run
```bash
cp .env.example .env && chmod 600 .env   # fill in the three tokens
# edit docker-compose.yml: MM_URL, MM_TEAM, PAIRS, network
docker compose up -d --build
docker compose logs -f
```
Expected log lines: `pair: mattermost ~… <-> slack #…`, `mattermost websocket connected`, `Bolt app is running!`.

## Configuration

| Variable | Description |
|---|---|
| `MM_URL` | Mattermost base URL (default `http://mattermost:8065`) |
| `MM_TEAM` | Mattermost team name |
| `MM_TOKEN` | Mattermost bot token |
| `SLACK_BOT_TOKEN` | Slack bot token `xoxb-…` |
| `SLACK_APP_TOKEN` | Slack app-level token `xapp-…` (`connections:write`) |
| `PAIRS` | `mm-channel:slack-channel[,mm-channel2:slack-channel2]` (Mattermost channel name from its URL, Slack name without `#`) |

To add a pair: invite both bots, extend `PAIRS`, restart the container.

## Behaviour and limits
- Messages appear as the bot, prefixed with the sender: `**name** (Slack): text`.
- Bridged: text, threads. Not bridged: files (a note is posted), edits, deletes, reactions.
- Thread mapping is kept in memory; after a restart, replies to older threads arrive as new messages.
- A wrong channel name makes the bridge exit at startup (all pairs stop) — check the logs after changes.
- If Mattermost rejects the websocket with `URL Blocked because of CORS`, the client is sending an `Origin`
  header; the bridge already disables it (`suppress_origin=True`).
