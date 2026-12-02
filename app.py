import re
from urllib.parse import quote, unquote, urlparse

import requests
from flask import Flask, Response, jsonify, request, stream_with_context

app = Flask(__name__)

KITS_JOBS_URL = "https://arpeggi.io/api/v2/ml-inference-jobs"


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
        "Accept": "application/json",
        "Origin": "https://app.kits.ai",
        "Referer": "https://app.kits.ai/",
    }

    try:
        r = requests.get(KITS_JOBS_URL, params=params, headers=headers, timeout=(4, 12))
        if r.status_code == 401:
            return jsonify({"ok": False, "error": "Invalid or expired Kits.ai Bearer token."}), 401
        r.raise_for_status()

        raw_jobs = r.json().get("data") or []
        jobs = [j for j in raw_jobs if str(j.get("jobStatus") or "").lower() == "success"]
        if not jobs:
            return jsonify({
                "ok": False,
                "error": f"No completed conversion found in project {project_id} (total jobs returned: {len(raw_jobs)}).",
            }), 404

        job = jobs[0]
        # Prefer full outputFile if paid, fall back to free-tier lossyOutputFile
        audio_url = find_audio_url(job.get("outputFile")) or find_audio_url(job.get("lossyOutputFile"))
        if not audio_url:
            return jsonify({
                "ok": False,
                "error": "Job found, but output URL field name differed.",
                "debug_keys": list((job.get("lossyOutputFile") or {}).keys()),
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
