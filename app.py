import json
import re
import time
import uuid

import requests
from flask import Flask, jsonify, request

app = Flask(__name__)

NOTRACK_URL = "https://notrack.ai/api/dispatch"
UA = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)
DELTA_TYPES = {"delta", "token", "chunk", "text_delta", "content_block_delta"}


def parse_body():
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    raw = request.get_data(as_text=True) or ""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {"message": raw.strip()} if raw.strip() else {}


def clean_reply(text, prompt=""):
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I)
    text = re.sub(r"<think>.*$", "", text, flags=re.S | re.I)
    text = re.sub(
        r"High demand right now[^\n.]*\.?\s*With Plus or Pro there'?s no waiting\.?",
        "",
        text,
        flags=re.I,
    )
    text = text.lstrip()
    if prompt and text.lower().startswith(prompt.lower()) and len(text) > len(prompt):
        after = text[len(prompt):]
        if after and not after[0].isspace():
            text = after.lstrip()
    return text.strip()


def split_pages(text, limit=1800, max_pages=5):
    rem = text.strip()
    pages = []
    while rem and len(pages) < max_pages:
        if len(rem) <= limit:
            pages.append(rem)
            rem = ""
            break
        if len(pages) == max_pages - 1:
            pages.append(rem[: limit - 3].rstrip() + "...")
            rem = ""
            break
        win = rem[:limit]
        idx = max(win.rfind("\n\n"), win.rfind("\n"), win.rfind(" "))
        if idx < int(limit * 0.55):
            idx = limit
        pages.append(rem[:idx].rstrip())
        rem = rem[idx:].lstrip()
    total = max(1, len(pages))
    while len(pages) < max_pages:
        pages.append("")
    return pages, total


def extract_piece(ev):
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
    if isinstance(choices, list) and choices:
        c0 = choices[0] if isinstance(choices[0], dict) else {}
        val = (c0.get("delta") or {}).get("content") or (c0.get("message") or {}).get("content")
        if isinstance(val, str):
            return val
    return ""


@app.route("/", methods=["GET"])
def home():
    return jsonify({"ok": True, "service": "notrack-api", "endpoints": ["/api/notrack"]})


@app.route("/api/notrack", methods=["POST"])
@app.route("/api/chat", methods=["POST"])
def notrack():
    t0 = time.time()
    data = parse_body()
    msg = str(data.get("message") or data.get("prompt") or data.get("user_input") or "").strip()
    if not msg:
        return jsonify({"ok": False, "error": "Message is required."}), 400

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

    chunks = []
    total_chars = 0
    try:
        with requests.post(
            NOTRACK_URL, headers=headers, json=payload, stream=True, timeout=(6, 25)
        ) as r:
            if not r.ok:
                return (
                    jsonify({"ok": False, "error": f"NoTrack error ({r.status_code}): {r.text[:200]}"}),
                    r.status_code,
                )
            try:
                for raw in r.iter_lines(chunk_size=1, decode_unicode=True):
                    if time.time() - t0 >= 30.0:
                        break
                    if not raw:
                        continue
                    line = raw.strip()
                    if not line or line.startswith(":") or line.startswith("event:"):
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
                    if etype in ("done", "end", "finish", "complete"):
                        break
                    if etype == "error":
                        if not chunks:
                            err = ev.get("error") or ev.get("message") or "Upstream stream error."
                            return jsonify({"ok": False, "error": str(err)}), 502
                        break
                    piece = extract_piece(ev)
                    if piece:
                        chunks.append(piece)
                        total_chars += len(piece)
                        if total_chars >= 9000:
                            break
            except requests.RequestException:
                if not chunks:
                    raise
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502

    full_text = clean_reply("".join(chunks), prompt=msg)
    if not full_text:
        return jsonify({"ok": False, "error": "Empty reply from NoTrack."}), 502

    pages, total = split_pages(full_text, limit=1800, max_pages=5)
    return jsonify({
        "ok": True,
        "reply": full_text,
        "total": total,
        "p1": pages[0],
        "p2": pages[1],
        "p3": pages[2],
        "p4": pages[3],
        "p5": pages[4],
    })


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
