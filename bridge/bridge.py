"""Minimal two-way Slack <-> Mattermost channel bridge.

Slack side: Socket Mode (bot token xoxb + app-level token xapp), no public URL needed.
Mattermost side: REST API + websocket with a bot token.
Bridges plain text messages and threads. Edits, deletes, reactions and files are not bridged.
"""
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict

import requests
import websocket
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bridge")


def env(*names):
    for n in names:
        v = os.environ.get(n, "").strip()
        if v:
            return v
    raise SystemExit(f"missing env var: {names[0]}")


SLACK_BOT_TOKEN = env("SLACK_BOT_TOKEN", "MATTERBRIDGE_SLACK_COMPANY_TOKEN")
SLACK_APP_TOKEN = env("SLACK_APP_TOKEN")
MM_TOKEN = env("MM_TOKEN", "MATTERBRIDGE_MATTERMOST_CX_TOKEN")
MM_URL = os.environ.get("MM_URL", "http://mattermost:8065").rstrip("/")
MM_TEAM = env("MM_TEAM")
# "mm-channel:slack-channel,mm-channel2:slack-channel2"
PAIRS = [p.split(":", 1) for p in env("PAIRS").split(",") if p.strip()]


class LRU(OrderedDict):
    def __init__(self, cap=5000):
        super().__init__()
        self.cap = cap

    def put(self, k, v):
        self[k] = v
        self.move_to_end(k)
        while len(self) > self.cap:
            self.popitem(last=False)


slack_to_mm = LRU()  # slack ts -> mm post id
mm_to_slack = LRU()  # mm post id -> slack ts

# ---------------- Mattermost REST ----------------
mm = requests.Session()
mm.headers["Authorization"] = f"Bearer {MM_TOKEN}"


def mm_get(path):
    r = mm.get(f"{MM_URL}/api/v4{path}", timeout=15)
    r.raise_for_status()
    return r.json()


MM_ME = mm_get("/users/me")["id"]
mm_users = {}


def mm_username(uid):
    if uid not in mm_users:
        u = mm_get(f"/users/{uid}")
        mm_users[uid] = u.get("nickname") or u["username"]
    return mm_users[uid]


# ---------------- Slack ----------------
app = App(token=SLACK_BOT_TOKEN)
auth = app.client.auth_test()
SLACK_BOT_ID = auth["bot_id"]

slack_channels = {}
cursor = None
while True:
    resp = app.client.conversations_list(types="public_channel", limit=1000, cursor=cursor, exclude_archived=True)
    for c in resp["channels"]:
        slack_channels[c["name"]] = c["id"]
    cursor = resp.get("response_metadata", {}).get("next_cursor")
    if not cursor:
        break

mm_ch_to_slack, slack_ch_to_mm = {}, {}
for mm_name, slack_name in PAIRS:
    mm_id = mm_get(f"/teams/name/{MM_TEAM}/channels/name/{mm_name.strip()}")["id"]
    slack_id = slack_channels.get(slack_name.strip().lstrip("#"))
    if not slack_id:
        raise SystemExit(f"slack channel not found or bot can't see it: {slack_name}")
    mm_ch_to_slack[mm_id] = slack_id
    slack_ch_to_mm[slack_id] = mm_id
    log.info("pair: mattermost ~%s (%s) <-> slack #%s (%s)", mm_name, mm_id, slack_name, slack_id)

slack_users = {}


def slack_username(uid):
    if uid not in slack_users:
        u = app.client.users_info(user=uid)["user"]
        p = u.get("profile", {})
        slack_users[uid] = p.get("display_name") or p.get("real_name") or u["name"]
    return slack_users[uid]


def slack_to_markdown(text):
    text = re.sub(r"<@(U[A-Z0-9]+)>", lambda m: "@" + slack_username(m.group(1)), text)
    text = re.sub(r"<#C[A-Z0-9]+\|([^>]+)>", r"#\1", text)
    text = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"[\2](\1)", text)
    text = re.sub(r"<(https?://[^>]+)>", r"\1", text)
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def markdown_to_slack(text):
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"<\2|\1>", text)
    return text


@app.event("message")
def on_slack_message(event, logger):
    if event.get("subtype") not in (None, "thread_broadcast", "file_share"):
        return
    if event.get("bot_id") == SLACK_BOT_ID:
        return  # our own relayed message
    mm_channel = slack_ch_to_mm.get(event.get("channel"))
    if not mm_channel:
        return
    text = slack_to_markdown(event.get("text", ""))
    if event.get("files"):
        text += "\n_(file attached in Slack, not bridged)_"
    if not text.strip():
        return
    name = slack_username(event["user"]) if event.get("user") else "bot"
    body = {"channel_id": mm_channel, "message": f"**{name}** (Slack): {text}"}
    thread_ts = event.get("thread_ts")
    if thread_ts and thread_ts != event["ts"] and thread_ts in slack_to_mm:
        body["root_id"] = slack_to_mm[thread_ts]
    r = mm.post(f"{MM_URL}/api/v4/posts", json=body, timeout=15)
    if r.ok:
        pid = r.json()["id"]
        slack_to_mm.put(event["ts"], pid)
        mm_to_slack.put(pid, event["ts"])
    else:
        log.error("mattermost post failed: %s %s", r.status_code, r.text[:200])


# ---------------- Mattermost websocket ----------------
def on_mm_ws_message(ws, raw):
    try:
        msg = json.loads(raw)
        if msg.get("event") != "posted":
            return
        post = json.loads(msg["data"]["post"])
        if post.get("user_id") == MM_ME or post.get("type"):
            return  # our own relayed message, or a system message
        slack_channel = mm_ch_to_slack.get(post.get("channel_id"))
        if not slack_channel:
            return
        text = markdown_to_slack(post.get("message", ""))
        if post.get("file_ids"):
            text += "\n_(file attached in Mattermost, not bridged)_"
        if not text.strip():
            return
        kwargs = {"channel": slack_channel, "text": f"*{mm_username(post['user_id'])}* (Mattermost): {text}"}
        root = post.get("root_id")
        if root and root in mm_to_slack:
            kwargs["thread_ts"] = mm_to_slack[root]
        resp = app.client.chat_postMessage(**kwargs)
        mm_to_slack.put(post["id"], resp["ts"])
        slack_to_mm.put(resp["ts"], post["id"])
    except Exception:
        log.exception("failed to relay mattermost message")


def run_mm_ws():
    ws_url = MM_URL.replace("http", "ws", 1) + "/api/v4/websocket"
    while True:
        ws = websocket.WebSocketApp(
            ws_url,
            header=[f"Authorization: Bearer {MM_TOKEN}"],
            on_open=lambda w: log.info("mattermost websocket connected"),
            on_message=on_mm_ws_message,
            on_error=lambda w, e: log.error("mattermost websocket error: %s", e),
        )
        ws.run_forever(ping_interval=30, ping_timeout=10, suppress_origin=True)
        log.warning("mattermost websocket closed, reconnecting in 5s")
        time.sleep(5)


if __name__ == "__main__":
    threading.Thread(target=run_mm_ws, daemon=True).start()
    log.info("starting slack socket mode")
    SocketModeHandler(app, SLACK_APP_TOKEN).start()
