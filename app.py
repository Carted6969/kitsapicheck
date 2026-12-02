import re
from urllib.parse import quote, unquote, urlparse

import requests
from flask import Flask, Response, jsonify, request, stream_with_context

app = Flask(__name__)

KITS_JOBS_URL = "https://arpeggi.io/api/v2/ml-inference-jobs"
BROWSER_UA = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)


def extract_project_id(raw):
    s = str(raw or "").strip()
    m = re.search(r"projectId=(\d+)", s)
    if m:
        return m.group(1)
    m = re.search(r"(\d{4,})", s)
    return m.group(1) if m else ""


def find_audio_url(file_obj):
    if isinstance(file_obj, str) and file_obj.startswith("http"):
        return file_obj
    if isinstance(file_obj, dict):
        for key in ("url", "signedUrl", "downloadUrl", "fileUrl", "src"):
            val = file_obj.get(key)
            if isinstance(val, str) and val.startswith("http"):
                return val
    return None


@app.route("/")
def home():
    return jsonify({"ok": True, "service": "kits-dl"})


@app.route("/api/kits-dl", methods=["POST"])
def kits_dl():
    data = request.get_json(silent=True) or {}
    project_id = extract_project_id(data.get("project"))
    token = str(data.get("token") or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    if not project_id or not token:
        return jsonify({"ok": False, "error": "Provide a Kits Studio project URL/ID and Bearer token."}), 400

    params = {
        "orderBy": "createdAt",
        "order": "desc",
        "projectId": project_id,
        "preloadVoiceModel": "true",
        "perPage": "10",
        "page": "1",
    }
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

        payload = r.json()
        raw_jobs = payload.get("data") or []

        # Fallback: check if any jobs exist on the account without projectId filter
        if not raw_jobs:
            r2 = requests.get(
                KITS_JOBS_URL,
                params={"orderBy": "createdAt", "order": "desc", "perPage": "5", "page": "1"},
                headers=headers,
                timeout=(4, 12),
            )
            p2 = r2.json() if r2.ok else {}
            acct_jobs = p2.get("data") or []
            return jsonify({
                "ok": False,
                "error": (
                    f"0 jobs in project {project_id}. "
                    f"Account total without filter: {len(acct_jobs)} (HTTP {r2.status_code}). "
                    f"Raw meta: {payload.get('meta')}"
                ),
            }), 404

        jobs = [j for j in raw_jobs if str(j.get("jobStatus") or "").lower() == "success"]
        if not jobs:
            return jsonify({
                "ok": False,
                "error": f"Found {len(raw_jobs)} jobs in project {project_id}, none with jobStatus=success.",
            }), 404

        job = jobs[0]
        audio_url = find_audio_url(job.get("outputFile")) or find_audio_url(job.get("lossyOutputFile"))
        if not audio_url:
            return jsonify({
                "ok": False,
                "error": f"Job {job.get('id')} found, but output URL key differed: {list((job.get('lossyOutputFile') or {}).keys())}",
            }), 502

        orig_name = (job.get("metadata") or {}).get("originalInputFileName") or f"kits_{job.get('id')}"
        base_name = re.sub(r"\.[^.]+$", "", orig_name)
        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", base_name) + "_kits.mp3"

        proxy_url = f"{request.url_root.rstrip('/')}/api/kits-proxy?name={quote(safe_name)}&url={quote(audio_url, safe='')}"
        return jsonify({
            "ok": True,
            "job_id": job.get("id"),
            "filename": safe_name,
            "duration_sec": round((job.get("audioDurationMs") or 0) / 1000, 1),
            "download_url": proxy_url,
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/kits-proxy", methods=["GET"])
def kits_proxy():
    target = unquote(request.args.get("url") or "").strip()
    filename = re.sub(r"[^a-zA-Z0-9._-]", "_", request.args.get("name") or "kits_voice.mp3")

    parsed = urlparse(target)
    allowed_hosts = (".r2.cloudflarestorage.com", ".amazonaws.com")
    if parsed.scheme != "https" or not parsed.netloc.endswith(allowed_hosts):
        return jsonify({"ok": False, "error": "Invalid audio host."}), 400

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
