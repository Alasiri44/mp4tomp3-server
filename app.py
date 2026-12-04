import os
import uuid
import threading
import subprocess
import re
import tempfile
from flask import Flask, request, jsonify, send_file
from flask_cors import CORS

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = None
CORS(app)

TEMP_DIR = tempfile.gettempdir()

UPLOAD_DIR = os.path.join(TEMP_DIR, "video_converter_uploads")
OUTPUT_DIR = os.path.join(TEMP_DIR, "video_converter_outputs")

os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)

jobs = {}


def get_duration(video_path: str) -> float:
    """Use ffprobe to get the total duration in seconds."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            video_path,
        ],
        capture_output=True,
        text=True,
    )
    try:
        return float(result.stdout.strip())
    except ValueError:
        return 0.0


def convert(job_id: str, video_path: str, output_path: str):
    try:
        jobs[job_id]["status"] = "converting"
        jobs[job_id]["progress"] = 0

        total_duration = get_duration(video_path)

        # -progress pipe:2 makes ffmpeg emit machine-readable key=value
        # progress lines to stderr every 0.5s — much faster to parse
        process = subprocess.Popen(
            [
                "ffmpeg", "-y",
                "-i", video_path,
                "-vn",                      # strip video
                "-acodec", "libmp3lame",
                "-q:a", "4",                # good quality, faster than q:a 2
                "-compression_level", "0",  # fastest mp3 encoding
                "-threads", "0",            # use all available CPU cores
                "-progress", "pipe:2",      # structured progress to stderr
                "-stats_period", "0.5",     # update every 0.5 seconds
                "-nostats",                 # suppress the default stats line
                output_path,
            ],
            stderr=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            text=True,
        )

        # -progress emits lines like: out_time_ms=12345678
        time_us_pattern = re.compile(r"out_time_ms=(\d+)")

        for line in process.stderr:
            match = time_us_pattern.search(line)
            if match and total_duration > 0:
                current = int(match.group(1)) / 1_000_000  # microseconds → seconds
                pct = int((current / total_duration) * 100)
                jobs[job_id]["progress"] = min(pct, 99)

        process.wait()

        if process.returncode != 0:
            raise RuntimeError("ffmpeg conversion failed")

        jobs[job_id]["status"] = "done"
        jobs[job_id]["progress"] = 100
        jobs[job_id]["output_path"] = output_path

        try:
            os.remove(video_path)
        except Exception:
            pass

    except Exception as e:
        jobs[job_id]["status"] = "error"
        jobs[job_id]["error"] = str(e)
        try:
            os.remove(video_path)
        except Exception:
            pass


@app.route("/convert", methods=["POST"])
def start_conversion():
    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files["file"]
    if not file.filename.lower().endswith(".mp4"):
        return jsonify({"error": "Only MP4 files are supported"}), 400

    job_id = str(uuid.uuid4())
    original_name = os.path.splitext(file.filename)[0]

    video_path = os.path.join(UPLOAD_DIR, f"{job_id}.mp4")
    output_path = os.path.join(OUTPUT_DIR, f"{job_id}.mp3")

    file.save(video_path)

    jobs[job_id] = {
        "status": "queued",
        "progress": 0,
        "output_path": None,
        "error": None,
        "original_name": original_name,
    }

    thread = threading.Thread(target=convert, args=(job_id, video_path, output_path))
    thread.daemon = True
    thread.start()

    return jsonify({"job_id": job_id}), 202


@app.route("/status/<job_id>", methods=["GET"])
def get_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    return jsonify({
        "status": job["status"],
        "progress": job["progress"],
        "error": job.get("error"),
        "original_name": job.get("original_name"),
    })


@app.route("/download/<job_id>", methods=["GET"])
def download(job_id: str):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job["status"] != "done":
        return jsonify({"error": "File not ready"}), 400

    output_path = job["output_path"]
    original_name = job.get("original_name", job_id)
    download_name = f"{original_name}.mp3"

    return send_file(
        output_path,
        as_attachment=True,
        download_name=download_name,
        mimetype="audio/mpeg",
    )


if __name__ == "__main__":
    app.run(port=5000)