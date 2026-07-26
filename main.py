"""
YouTube Takeover — Script Generation API
Runs on Railway. Receives the user's claude.ai session cookie from the
frontend and uses it to call claude.ai server-side — no CORS, no API key.

Environment variables to set in Railway:
  APP_SECRET  — shared secret, must match your site password
"""

import os
import uuid
import json
import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36"
)

DEFAULT_PROMPT = """You are an expert short-form video scriptwriter working on a content library with two channels: Dramacore (dramatic story-style reels) and Dashcam (dashcam/real-footage commentary clips).

You'll be given a source video URL, which channel it's for, and optional creator notes. Write a punchy, ready-to-record voiceover script based on the source material, matching the tone of the channel it's for. Keep it tight — short-form attention spans. Output ONLY the finished script, no preamble, no headers, no markdown."""


def claude_headers(session_key: str) -> dict:
    """Build headers that look like a real claude.ai browser session."""
    return {
        "Cookie": f"sessionKey={session_key}",
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
        "Referer": "https://claude.ai/",
        "Origin": "https://claude.ai",
        "anthropic-client-platform": "web_claude_ai",
    }


async def fetch_org_id(client: httpx.AsyncClient, session_key: str) -> str:
    """Fetch the user's org ID from claude.ai using their session cookie."""
    resp = await client.get(
        "https://claude.ai/api/organizations",
        headers=claude_headers(session_key),
        timeout=15,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to fetch org ID: HTTP {resp.status_code} — is the session cookie valid?")
    data = resp.json()
    orgs = data if isinstance(data, list) else data.get("organizations", [])
    if not orgs:
        raise RuntimeError("No organizations found — session cookie may be expired")
    org_id = orgs[0].get("uuid") or orgs[0].get("id")
    if not org_id:
        raise RuntimeError("Could not parse org ID from response")
    return org_id


async def create_conversation(client: httpx.AsyncClient, session_key: str, org_id: str) -> str:
    """Create a fresh claude.ai conversation and return its UUID."""
    resp = await client.post(
        f"https://claude.ai/api/organizations/{org_id}/chat_conversations",
        headers=claude_headers(session_key),
        json={"name": "", "uuid": str(uuid.uuid4())},
        timeout=20,
    )
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"create_conversation failed: HTTP {resp.status_code} — {resp.text[:200]}")
    data = resp.json()
    convo_id = data.get("uuid") or data.get("id")
    if not convo_id:
        raise RuntimeError(f"No conversation ID in response: {data}")
    return convo_id


async def send_message(
    client: httpx.AsyncClient,
    session_key: str,
    org_id: str,
    convo_id: str,
    system_prompt: str,
    user_message: str,
) -> str:
    """Send a message and collect the full SSE stream into one string."""
    async with client.stream(
        "POST",
        f"https://claude.ai/api/organizations/{org_id}/chat_conversations/{convo_id}/completion",
        headers=claude_headers(session_key),
        json={
            "prompt": user_message,
            "model": "claude-sonnet-4-6",
            "timezone": "UTC",
            "attachments": [],
            "files": [],
            "parent_message_uuid": None,
            "system_prompt": system_prompt,
            "rendering_mode": "raw",
            "request_id": str(uuid.uuid4()),
        },
        timeout=90,
    ) as resp:
        if resp.status_code != 200:
            body = await resp.aread()
            raise RuntimeError(f"completion failed: HTTP {resp.status_code} — {body[:300]}")

        script = ""
        async for line in resp.aiter_lines():
            if not line.startswith("data: "):
                continue
            try:
                obj = json.loads(line[6:])
                if (
                    obj.get("type") == "content_block_delta"
                    and obj.get("delta", {}).get("type") == "text_delta"
                ):
                    script += obj["delta"]["text"]
            except Exception:
                pass

        return script.strip()


# ── Routes ─────────────────────────────────────────────────────────────────

@app.get("/")
async def health():
    return {"status": "ok", "service": "YTT Script Generator"}



@app.post("/debug")
async def debug(request: Request):
    body = await request.json()
    app_secret = os.environ.get("APP_SECRET", "")
    return JSONResponse({
        "received_secret": body.get("secret", ""),
        "env_secret": app_secret,
        "match": body.get("secret", "") == app_secret,
        "env_secret_len": len(app_secret),
        "received_secret_len": len(body.get("secret", ""))
    })
@app.post("/generate-script")
async def generate_script(request: Request):
    body = await request.json()

    url           = body.get("url", "").strip()
    notes         = body.get("notes", "")
    channel       = body.get("channel", "")
    prompt_tmpl   = body.get("promptTemplate", "")
    secret        = body.get("secret", "")
    claude_session = body.get("claudeSession", "").strip()  # sessionKey from the browser

    # Auth check
    app_secret = os.environ.get("APP_SECRET", "")
    if not app_secret or secret != app_secret:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    if not url:
        return JSONResponse({"error": "Missing url"}, status_code=400)

    if not claude_session:
        return JSONResponse(
            {"error": "No Claude session — sign in to Claude.ai in Settings first"},
            status_code=401,
        )

    system_prompt = prompt_tmpl.strip() if prompt_tmpl.strip() else DEFAULT_PROMPT

    user_message = "\n".join(filter(None, [
        f"Video URL: {url}",
        f"Channel: {channel}" if channel else None,
        f"Creator notes: {notes}" if notes else "Creator notes: (none given)",
        "",
        "Write the script now.",
    ]))

    try:
        async with httpx.AsyncClient() as client:
            # Fetch org ID dynamically using the user's session
            org_id   = await fetch_org_id(client, claude_session)
            convo_id = await create_conversation(client, claude_session, org_id)
            script   = await send_message(client, claude_session, org_id, convo_id, system_prompt, user_message)

        if not script:
            return JSONResponse({"error": "Claude returned an empty response"}, status_code=502)

        return JSONResponse({"script": script})

    except Exception as e:
        print(f"generate_script error: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)
