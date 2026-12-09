import asyncio, json, re, time, uuid
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI()

NOTRACK_URL = "https://notrack.ai/api/dispatch"
UA = "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
DELTA_TYPES = frozenset({"delta", "token", "chunk", "text_delta", "content_block_delta"})
DONE_TYPES = frozenset({"done", "end", "finish", "complete"})

RE_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
RE_THINK_OPEN = re.compile(r"<think>.*$", re.S | re.I)
RE_BANNER = re.compile(r"High demand right now[^\n.]*\.?\s*With Plus or Pro there'?s no waiting\.?", re.I)

_client = None
_client_loop = None


def get_client() -> httpx.AsyncClient:
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        _client = httpx.AsyncClient(
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=25),
            follow_redirects=True,
        )
        _client_loop = loop
    return _client


async def parse_body(request: Request) -> dict:
    raw = (await request.body()).decode("utf-8", errors="ignore").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {"message": raw}


def clean_reply(text: str, prompt: str = "") -> str:
    text = RE_BANNER.sub("", RE_THINK_OPEN.sub("", RE_THINK.sub("", text))).lstrip()
    if prompt and len(text) > len(prompt) and text.lower().startswith(prompt.lower()):
        after = text[len(prompt):]
        if after and not after[0].isspace():
            text = after.lstrip()
    return text.strip()


def split_pages(text: str, limit: int = 1800, max_pages: int = 5):
    rem, pages, min_break = text.strip(), [], int(limit * 0.55)
    while rem and len(pages) < max_pages:
        if len(rem) <= limit:
            pages.append(rem)
            break
        if len(pages) == max_pages - 1:
            pages.append(rem[: limit - 3].rstrip() + "...")
            break
        win = rem[:limit]
        idx = max(win.rfind("\n\n"), win.rfind("\n"), win.rfind(" "))
        if idx < min_break:
            idx = limit
        pages.append(rem[:idx].rstrip())
        rem = rem[idx:].lstrip()
    total = max(1, len(pages))
    pages.extend([""] * (max_pages - len(pages)))
    return pages, total


def extract_piece(ev: dict) -> str:
    etype = str(ev.get("type") or "").lower()
    if etype:
        if etype not in DELTA_TYPES:
            return ""
        if isinstance(ev.get("chunk"), str):
            return ev["chunk"]
        delta = ev.get("delta")
        if isinstance(delta, dict):
            val = delta.get("content") or delta.get("text")
            if isinstance(val, str):
                return val
        for k in ("content", "text", "token"):
            if isinstance(ev.get(k), str):
                return ev[k]
        return ""
    choices = ev.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        c0 = choices[0]
        val = (c0.get("delta") or {}).get("content") or (c0.get("message") or {}).get("content")
        if isinstance(val, str):
            return val
    return ""


@app.get("/")
async def home():
    return {"ok": True, "service": "notrack-fastapi", "endpoints": ["/api/notrack"]}


@app.post("/api/notrack")
@app.post("/api/chat")
async def notrack(request: Request):
    t0 = time.monotonic()
    data = await parse_body(request)
    msg = str(data.get("message") or data.get("prompt") or data.get("user_input") or "").strip()
    if not msg:
        return JSONResponse({"ok": False, "error": "Message is required."}, status_code=400)

    try:
        budget = max(8.0, min(28.0, float(data.get("timeout") or 24.0)))
    except Exception:
        budget = 24.0
    deadline = t0 + budget

    sid = uuid.uuid4().hex
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json, text/plain, */*",
        "Origin": "https://notrack.ai",
        "Referer": "https://notrack.ai/chat",
        "User-Agent": UA,
        "Cookie": f"si_usr_id={sid}; si_ses_id={sid}; uid={uuid.uuid4()}",
    }
    payload = {
        "user_input": msg[:4000],
        "mode": str(data.get("mode") or "usual"),
        "model": str(data.get("model") or "C"),
        "persona": str(data.get("persona") or "normal"),
        "max_turns": 6,
        "chat_id": data.get("chat_id") or None,
        "attachments": [],
        "regenerate": False,
    }

    chunks, total_chars, partial = [], 0, False
    req_timeout = httpx.Timeout(connect=6.0, read=budget, write=10.0, pool=5.0)

    try:
        async with get_client().stream("POST", NOTRACK_URL, headers=headers, json=payload, timeout=req_timeout) as r:
            if r.status_code >= 400:
                err_txt = (await r.aread()).decode("utf-8", errors="ignore")[:200]
                return JSONResponse({"ok": False, "error": f"NoTrack error ({r.status_code}): {err_txt}"}, status_code=r.status_code)

            lines = r.aiter_lines()
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    partial = True
                    break
                step = min(rem, 8.0) if chunks else rem
                try:
                    raw = await asyncio.wait_for(lines.__anext__(), timeout=step)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    if chunks:
                        partial = True
                        break
                    return JSONResponse({"ok": False, "error": "NoTrack queue took too long (>24s). Try again."}, status_code=504)

                line = raw.strip()
                if not line or line[0] == ":" or line.startswith("event:"):
                    continue
                if line.startswith("data:"):
                    line = line[5:].strip()
                if not line:
                    continue
                if line == "[DONE]":
                    break

                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue

                etype = str(ev.get("type") or "").lower()
                if etype in DONE_TYPES:
                    break
                if etype == "error":
                    if not chunks:
                        return JSONResponse({"ok": False, "error": str(ev.get("error") or ev.get("message") or "Upstream error.")}, status_code=502)
                    break

                piece = extract_piece(ev)
                if piece:
                    chunks.append(piece)
                    total_chars += len(piece)
                    if total_chars >= 9000:
                        break
    except Exception as exc:
        if not chunks:
            return JSONResponse({"ok": False, "error": str(exc) or "Upstream stream error."}, status_code=502)
        partial = True

    full_text = clean_reply("".join(chunks), prompt=msg)
    if not full_text:
        return JSONResponse({"ok": False, "error": "Empty reply from NoTrack."}, status_code=502)

    pages, total = split_pages(full_text, limit=1800, max_pages=5)
    return {
        "ok": True,
        "partial": partial,
        "reply": full_text,
        "total": total,
        "p1": pages[0],
        "p2": pages[1],
        "p3": pages[2],
        "p4": pages[3],
        "p5": pages[4],
    }
