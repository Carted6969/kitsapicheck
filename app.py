import json
import re
import time
import uuid
from urllib.parse import quote, urlparse

import requests
from flask import Flask, Response, jsonify, request, stream_with_context

app = Flask(__name__)

NOTRACK_DISPATCH_URL = "https://notrack.ai/api/dispatch"
KITS_JOBS_URL = "https://arpeggi.io/api/v2/ml-inference-jobs"

BROWSER_UA = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)


def extract_project_id(raw):
    s = str(raw or "").strip()
    if not s or s.lower() == "latest":
        return ""
    m = re.search(r"projectId=(\d+)", s)
    if m:
        return m.group(1)
    m = re.search(r"(\d{4,})", s)
    return m.group(1) if m else ""


def find_audio_url(obj):
    if isinstance(obj, str) and obj.startswith("http"):
        return obj
    if isinstance(obj, dict):
        for key in ("url", "signedUrl", "downloadUrl", "fileUrl", "src", "presignedUrl", "href"):
            val = obj.get(key)
            if isinstance(val, str) and val.startswith("http"):
                return val
        for val in obj.values():
            found = find_audio_url(val)
            if found:
                return found
    if isinstance(obj, list):
        for item in obj:
            found = find_audio_url(item)
            if found:
                return found
    return None


@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "ok": True,
        "service": "kitsapicheck",
        "endpoints": ["/api/notrack", "/api/kits-dl", "/api/kits-proxy"],
    })


@app.route("/api/notrack", methods=["POST"])
def notrack_chat():
    data = request.get_json(silent=True) or {}
    user_msg = str(data.get("message") or "").strip()
    if not user_msg:
        return jsonify({"ok": False, "error": "Missing message."}), 400

    guest_uid = str(uuid.uuid4())
    chat_id = str(uuid.uuid4())

    headers = {
        "Accept": "*/*",
        "Accept-Language": "en-GB,en-US;q=0.9,en;q=0.8",
        "Content-Type": "application/json",
        "Cookie": f"uid={guest_uid}",
        "Origin": "https://notrack.ai",
        "Referer": "https://notrack.ai/chat",
        "User-Agent": BROWSER_UA,
    }
    payload = {
        "user_input": user_msg,
        "mode": "usual",
        "model": "C",
        "persona": "normal",
        "max_turns": 6,
        "chat_id": chat_id,
        "attachments": [],
        "regenerate": False,
        "edit": False,
        "edit_mid": None,
        "via": "typed",
    }

    chunks = []
    busy_note = ""
    last_event = None
    deadline = time.time() + 8.5

    try:
        with requests.post(
            NOTRACK_DISPATCH_URL,
            json=payload,
            headers=headers,
            stream=True,
            timeout=(4, 8),
        ) as r:
            if not r.ok:
                return jsonify({
                    "ok": False,
                    "error": f"NoTrack HTTP {r.status_code}: {r.text[:250]}",
                }), r.status_code

            for raw_line in r.iter_lines(decode_unicode=True):
                if time.time() > deadline:
                    break
                if not raw_line:
                    continue
                line = raw_line.strip()
                if not line.startswith("data:"):
                    continue

                body = line[5:].strip()
                if not body or body == "[DONE]":
                    break

                try:
                    evt = json.loads(body)
                except ValueError:
                    continue

                last_event = evt
                evt_type = evt.get("type")

                if evt_type == "delta":
                    piece = evt.get("chunk")
                    if piece:
                        chunks.append(piece)
                        if sum(len(c) for c in chunks) >= 3500:
                            break
                elif evt_type == "busy":
                    busy_note = evt.get("text") or "High demand"
                elif evt_type in ("done", "end", "finish", "complete"):
                    break
                elif evt_type == "error":
                    return jsonify({
                        "ok": False,
                        "error": evt.get("text") or evt.get("message") or str(evt),
                    }), 502

        reply = "".join(chunks).strip()
        if not reply:
            return jsonify({
                "ok": False,
                "error": f"No text streamed before timeout. Busy: '{busy_note}' | Last event: {str(last_event)[:200]}",
            }), 504

        return jsonify({"ok": True, "reply": reply})
    except requests.exceptions.ReadTimeout:
        reply = "".join(chunks).strip()
        if reply:
            return jsonify({"ok": True, "reply": reply})
        return jsonify({"ok": False, "error": "NoTrack took too long to start replying. Try again."}), 504
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/kits-dl", methods=["POST"])
def kits_dl():
    data = request.get_json(silent=True) or {}
    project_id = extract_project_id(data.get("project"))
    token = str(data.get("token") or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    if not token:
        return jsonify({"ok": False, "error": "Missing Kits.ai Bearer token."}), 400

    params = {
        "orderBy": "createdAt",
        "order": "desc",
        "preloadVoiceModel": "true",
        "perPage": "10",
        "page": "1",
    }
    if project_id:
        params["projectId"] = project_id

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://app.kits.ai",
        "Referer": "https://app.kits.ai/",
        "User-Agent": BROWSER_UA,
    }

    try:
        r = requests.get(KITS_JOBS_URL, params=params, headers=headers, timeout=(4, 12))
        if r.status_code == 401:
            return jsonify({"ok": False, "error": "Invalid or expired Kits.ai Bearer token (401)."}), 401
        r.raise_for_status()

        raw_jobs = r.json().get("data") or []

        if not raw_jobs and not project_id:
            r2 = requests.get(
                KITS_JOBS_URL,
                params={**params, "type": "project"},
                headers=headers,
                timeout=(4, 12),
            )
            if r2.ok:
                raw_jobs = r2.json().get("data") or []

        success_jobs = [
            j for j in raw_jobs
            if str(j.get("jobStatus") or j.get("status") or "").lower() == "success"
        ]
        if not success_jobs:
            hint = " Pass a Studio project ID/link like `#kitdl 6341738`." if not project_id else ""
            return jsonify({
                "ok": False,
                "error": f"No completed conversions found (fetched {len(raw_jobs)} jobs).{hint}",
            }), 404

        job = success_jobs[0]
        audio_url = find_audio_url(job.get("outputFile")) or find_audio_url(job.get("lossyOutputFile"))
        if not audio_url:
            return jsonify({
                "ok": False,
                "error": f"Job {job.get('id')} found, but no audio URL in lossyOutputFile: {str(job.get('lossyOutputFile'))[:250]}",
            }), 502

        orig_name = (job.get("metadata") or {}).get("originalInputFileName") or f"kits_{job.get('id')}"
        base_name = re.sub(r"\.[^.]+$", "", orig_name)
        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", base_name) + "_kits.mp3"

        proxy_url = f"{request.url_root.rstrip('/')}/api/kits-proxy?name={quote(safe_name)}&url={quote(audio_url, safe='')}"
        return jsonify({
            "ok": True,
            "job_id": job.get("id"),
            "project_id": job.get("projectId"),
            "filename": safe_name,
            "duration_sec": round((job.get("audioDurationMs") or 0) / 1000, 1),
            "download_url": proxy_url,
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/kits-proxy", methods=["GET"])
def kits_proxy():
    target = (request.args.get("url") or "").strip()
    filename = re.sub(r"[^a-zA-Z0-9._-]", "_", request.args.get("name") or "kits_voice.mp3")

    parsed = urlparse(target)
    allowed_hosts = (
        ".r2.cloudflarestorage.com",
        ".amazonaws.com",
        ".cloudfront.net",
        ".storage.googleapis.com",
        ".kits.ai",
        ".arpeggi.io",
    )
    if parsed.scheme != "https" or not parsed.netloc.endswith(allowed_hosts):
        return jsonify({"ok": False, "error": f"Invalid audio host: {parsed.netloc}"}), 400

    upstream = requests.get(target, stream=True, timeout=(5, 30))
    if upstream.status_code >= 400:
        return jsonify({"ok": False, "error": f"Audio link expired or unavailable ({upstream.status_code})."}), upstream.status_code

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=131072):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    resp_headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "no-store",
    }
    if upstream.headers.get("Content-Length"):
        resp_headers["Content-Length"] = upstream.headers["Content-Length"]

    return Response(
        stream_with_context(generate()),
        mimetype=upstream.headers.get("Content-Type", "audio/mpeg"),
        headers=resp_headers,
    )


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
