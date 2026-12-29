from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv
import httpx
import os
import json
import time
from collections import defaultdict, deque
import uvicorn

load_dotenv()

app = FastAPI(title="NexusAI — ChatGPT Clone")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

# ── Current Groq Models (as of Aug 2026) ──────────────
# Old llama models are deprecated; updated to production + preview models
DEFAULT_MODEL = "openai/gpt-oss-120b"
ALLOWED_MODELS = {
    "openai/gpt-oss-120b",          # Flagship — 120B, reasoning, tools
    "openai/gpt-oss-20b",           # Fast — 20B, great latency
    "groq/compound",                # Agentic system — web search + code exec
    "groq/compound-mini",           # Lightweight agentic
    "qwen/qwen3.6-27b",             # Preview — reasoning, 27B
}

# Max completion tokens per model (to avoid exceeding limits)
# Conservative caps to stay under the free/on-demand tier TPM limit (8,000 tokens/min).
# Groq counts max_tokens toward the per-minute budget even if the reply is shorter,
# so keep these well under the limit to avoid rate_limit_exceeded errors.
MAX_TOKENS = {
    "openai/gpt-oss-120b": 2048,
    "openai/gpt-oss-20b": 2048,
    "groq/compound": 2048,
    "groq/compound-mini": 2048,
    "qwen/qwen3.6-27b": 2048,
}

# ── Request limits ────────────────────────────────────
# The /chat endpoint spends the server's Groq quota, so bound what a single
# request can ask for. These caps are generous for normal chat use.
MAX_HISTORY_MESSAGES = 12        # turns forwarded upstream (TPM budget)
MAX_INPUT_MESSAGES = 50          # messages accepted in one request body
MAX_MESSAGE_CHARS = 12_000       # characters per message
MAX_TOTAL_CHARS = 32_000         # characters across forwarded messages
ALLOWED_ROLES = {"user", "assistant"}

# Simple in-memory per-IP rate limit. This is a speed bump against quota
# abuse, not a substitute for authentication: it does not span multiple
# server instances, and public deployments should still add real auth.
# Set CHAT_RATE_LIMIT_PER_MINUTE=0 to disable.
try:
    RATE_LIMIT_PER_MINUTE = int(os.getenv("CHAT_RATE_LIMIT_PER_MINUTE", "20"))
except ValueError:
    RATE_LIMIT_PER_MINUTE = 20
RATE_LIMIT_WINDOW_SECONDS = 60
_request_log: dict[str, deque] = defaultdict(deque)


def get_api_key() -> str:
    # Read at request time so key rotation / late env injection works.
    return os.getenv("GROQ_API_KEY", "").strip()


def client_ip(request: Request) -> str:
    # Only trust X-Forwarded-For when explicitly behind a known proxy;
    # otherwise clients could spoof it to dodge the rate limit.
    if os.getenv("TRUST_PROXY", "").lower() in {"1", "true", "yes"}:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def rate_limited(ip: str) -> bool:
    if RATE_LIMIT_PER_MINUTE <= 0:
        return False
    now = time.monotonic()
    log = _request_log[ip]
    while log and now - log[0] > RATE_LIMIT_WINDOW_SECONDS:
        log.popleft()
    if len(log) >= RATE_LIMIT_PER_MINUTE:
        return True
    log.append(now)
    # Opportunistically drop empty buckets so the dict doesn't grow forever.
    if len(_request_log) > 10_000:
        for key in [k for k, v in _request_log.items() if not v]:
            del _request_log[key]
    return False


def validate_messages(raw) -> tuple[list[dict] | None, str | None]:
    """Return (cleaned_messages, error_message). Exactly one is not None."""
    if not isinstance(raw, list) or not raw:
        return None, "messages must be a non-empty list."
    if len(raw) > MAX_INPUT_MESSAGES:
        return None, f"Too many messages (max {MAX_INPUT_MESSAGES})."

    cleaned = []
    total_chars = 0
    for item in raw:
        if not isinstance(item, dict):
            return None, "Each message must be an object with role and content."
        role = item.get("role")
        content = item.get("content")
        if role not in ALLOWED_ROLES:
            return None, "Message role must be 'user' or 'assistant'."
        if not isinstance(content, str) or not content.strip():
            return None, "Message content must be a non-empty string."
        if len(content) > MAX_MESSAGE_CHARS:
            return None, f"Message too long (max {MAX_MESSAGE_CHARS} characters)."
        total_chars += len(content)
        if total_chars > MAX_TOTAL_CHARS:
            return None, f"Conversation too long (max {MAX_TOTAL_CHARS} characters)."
        cleaned.append({"role": role, "content": content})

    # Keep only the most recent turns to stay well under the TPM budget on
    # the free/on-demand tier. Long histories otherwise trigger
    # rate_limit_exceeded. Drop a leading assistant turn left by truncation
    # so the forwarded history starts with a user message.
    cleaned = cleaned[-MAX_HISTORY_MESSAGES:]
    while cleaned and cleaned[0]["role"] == "assistant":
        cleaned.pop(0)
    if not cleaned:
        return None, "messages must contain at least one user message."
    return cleaned, None


def error_response(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": True, "message": message})


@app.get("/health")
async def health():
    """Deployment health check. Does not expose the API key itself."""
    return {"ok": True, "api_key_configured": bool(get_api_key()), "default_model": DEFAULT_MODEL}


@app.get("/api/models")
async def get_models():
    """Return available models for the frontend."""
    return {
        "default": DEFAULT_MODEL,
        "models": [
            {"id": "openai/gpt-oss-120b", "label": "GPT-OSS 120B · Flagship", "speed": "~500 t/s"},
            {"id": "openai/gpt-oss-20b", "label": "GPT-OSS 20B · Fast", "speed": "~1000 t/s"},
            {"id": "groq/compound", "label": "Compound · Agentic", "speed": "~450 t/s"},
            {"id": "groq/compound-mini", "label": "Compound Mini · Light", "speed": "~450 t/s"},
            {"id": "qwen/qwen3.6-27b", "label": "Qwen 3.6 27B · Reasoning", "speed": "~500 t/s"},
        ],
    }


@app.get("/", response_class=HTMLResponse)
async def home():
    path = os.path.join(STATIC_DIR, "index.html")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return HTMLResponse("<h1>Frontend not found</h1>", status_code=500)


@app.post("/chat")
async def chat(request: Request):
    """Stream chat completions from Groq with real SSE streaming."""
    if rate_limited(client_ip(request)):
        return error_response(429, "Too many requests. Please wait a minute and try again.")

    try:
        body = await request.json()
    except Exception:
        return error_response(400, "Request body must be valid JSON.")
    if not isinstance(body, dict):
        return error_response(400, "Request body must be a JSON object.")

    messages, validation_error = validate_messages(body.get("messages"))
    if validation_error:
        return error_response(400, validation_error)

    model = body.get("model", DEFAULT_MODEL)
    if not isinstance(model, str) or model not in ALLOWED_MODELS:
        model = DEFAULT_MODEL

    api_key = get_api_key()
    if not api_key:
        return error_response(
            503,
            "Server is not configured: GROQ_API_KEY is missing. "
            "Add it to the server environment or .env file.",
        )

    max_tokens = MAX_TOKENS.get(model, 2048)

    def sse_error(message: str, status: int | None = None) -> str:
        payload = {"error": True, "message": message}
        if status is not None:
            payload["status"] = status
        return f"data: {json.dumps(payload)}\n\n"

    async def stream_groq():
        try:
            async with httpx.AsyncClient(timeout=120) as client:
                async with client.stream(
                    "POST",
                    GROQ_URL,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": model,
                        "messages": messages,
                        "stream": True,
                        "max_tokens": max_tokens,
                        "temperature": 0.7,
                    },
                ) as resp:
                    if resp.status_code >= 400:
                        # Drain the body but don't leak upstream details
                        # (which can include account/quota info) to clients.
                        await resp.aread()
                        print(f"Groq API error: HTTP {resp.status_code}")
                        if resp.status_code in (401, 403):
                            message = "The server's Groq API key was rejected. Check GROQ_API_KEY."
                        elif resp.status_code == 429:
                            message = "Groq rate limit reached. Please wait a moment and try again."
                        else:
                            message = f"Groq API error (HTTP {resp.status_code}). Please try again."
                        yield sse_error(message, resp.status_code)
                        yield "data: [DONE]\n\n"
                        return

                    async for line in resp.aiter_lines():
                        if line.startswith("data: "):
                            data = line[6:]
                            if data.strip() == "[DONE]":
                                yield "data: [DONE]\n\n"
                                return
                            yield f"data: {data}\n\n"
        except httpx.TimeoutException:
            yield sse_error("Groq API timed out. Please try again.")
            yield "data: [DONE]\n\n"
        except httpx.ConnectError:
            yield sse_error("Could not connect to Groq API. Check your network or API key.")
            yield "data: [DONE]\n\n"
        except Exception as e:
            print(f"Unexpected error while streaming from Groq: {e!r}")
            yield sse_error("Unexpected server error. Please try again.")
            yield "data: [DONE]\n\n"

    return StreamingResponse(
        stream_groq(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# Serve /static/* (index.html itself is returned by the / route above).
# Mounted last so API routes take precedence.
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


if __name__ == "__main__":
    reload_enabled = os.getenv("UVICORN_RELOAD", "").lower() in {"1", "true", "yes"}
    try:
        port = int(os.getenv("PORT", "8000"))
    except ValueError:
        port = 8000
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=reload_enabled)
