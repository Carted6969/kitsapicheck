import re
from urllib.parse import quote, urlparse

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

    if not token:
        return jsonify({"ok": False, "error": "Missing Kits.ai Bearer token."}), 400

    params = {
        "orderBy": "createdAt",
        "order": "desc",
        "perPage": "25",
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

        raw_jobs = r.json().get("data") or []
        success_jobs = [
            j for j in raw_jobs
            if str(j.get("jobStatus") or j.get("status") or "").lower() == "success"
        ]
        if not success_jobs:
            return jsonify({"ok": False, "error": f"No completed conversions found (fetched {len(raw_jobs)} jobs)."}), 404

        if project_id:
            matched = [
                j for j in success_jobs
                if project_id in (
                    str(j.get("projectId") or ""),
                    str(j.get("id") or ""),
                    str(j.get("voiceModelId") or ""),
                )
            ]
            if not matched:
                found_ids = sorted({str(j.get("projectId")) for j in success_jobs if j.get("projectId")})
                return jsonify({
                    "ok": False,
                    "error": f"Project {project_id} not in recent jobs. Available project IDs: {', '.join(found_ids) or 'none'}. Run #kitdl latest instead.",
                }), 404
            job = matched[0]
        else:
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
