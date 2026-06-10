import os
import uuid
import json
import subprocess
import threading
from flask import Flask, request, jsonify, send_from_directory, render_template
from flask_cors import CORS

app = Flask(__name__)
CORS(app)

UPLOAD_FOLDER = "uploads"
OUTPUT_FOLDER = "outputs"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(OUTPUT_FOLDER, exist_ok=True)

# Track job status in memory
jobs = {}

# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/static/<path:path>")
def static_files(path):
    return send_from_directory("static", path)

@app.route("/outputs/<path:filename>")
def download_file(filename):
    return send_from_directory(OUTPUT_FOLDER, filename, as_attachment=True)


# ── 1. Download YouTube video ─────────────────────────────────────────────────

@app.route("/api/download", methods=["POST"])
def download_video():
    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    job_id = str(uuid.uuid4())[:8]
    jobs[job_id] = {"status": "downloading", "progress": 0, "message": "Downloading video..."}

    def run():
        try:
            out_path = os.path.join(UPLOAD_FOLDER, f"{job_id}.mp4")
            cmd = [
                "yt-dlp",
                "-f", "bestvideo[ext=mp4][height<=1080]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                "--merge-output-format", "mp4",
                "-o", out_path,
                "--no-playlist",
                url
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if result.returncode != 0:
                jobs[job_id] = {"status": "error", "message": result.stderr[-500:]}
                return

            # Get video duration
            probe = subprocess.run(
                ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", out_path],
                capture_output=True, text=True
            )
            duration = 0
            try:
                info = json.loads(probe.stdout)
                duration = float(info["format"]["duration"])
            except Exception:
                pass

            jobs[job_id] = {
                "status": "done",
                "file": f"{job_id}.mp4",
                "duration": duration,
                "message": "Download complete"
            }
        except subprocess.TimeoutExpired:
            jobs[job_id] = {"status": "error", "message": "Download timed out"}
        except Exception as e:
            jobs[job_id] = {"status": "error", "message": str(e)}

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"job_id": job_id})


# ── 2. Upload local video ─────────────────────────────────────────────────────

@app.route("/api/upload", methods=["POST"])
def upload_video():
    if "file" not in request.files:
        return jsonify({"error": "No file"}), 400
    f = request.files["file"]
    job_id = str(uuid.uuid4())[:8]
    path = os.path.join(UPLOAD_FOLDER, f"{job_id}.mp4")
    f.save(path)

    probe = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", path],
        capture_output=True, text=True
    )
    duration = 0
    try:
        info = json.loads(probe.stdout)
        duration = float(info["format"]["duration"])
    except Exception:
        pass

    return jsonify({"job_id": job_id, "status": "done", "file": f"{job_id}.mp4", "duration": duration})


# ── 3. Poll job status ────────────────────────────────────────────────────────

@app.route("/api/status/<job_id>")
def job_status(job_id):
    return jsonify(jobs.get(job_id, {"status": "unknown"}))


# ── 4. Build clip ─────────────────────────────────────────────────────────────

@app.route("/api/build", methods=["POST"])
def build_clip():
    data = request.json
    source_file = data.get("file")           # e.g. "abc123.mp4"
    start = data.get("start", "00:00:00")    # HH:MM:SS
    end = data.get("end", "00:01:00")
    fmt = data.get("format", "vertical")     # vertical | landscape | square
    captions = data.get("captions", True)
    cap_style = data.get("cap_style", "subtitles")  # subtitles | highlight | bold

    if not source_file:
        return jsonify({"error": "No source file"}), 400

    job_id = str(uuid.uuid4())[:8]
    jobs[job_id] = {"status": "processing", "progress": 5, "message": "Starting..."}

    def run():
        try:
            src = os.path.join(UPLOAD_FOLDER, source_file)
            tmp = os.path.join(OUTPUT_FOLDER, f"{job_id}_tmp.mp4")
            final = os.path.join(OUTPUT_FOLDER, f"{job_id}_clip.mp4")

            # Step 1 — Trim
            jobs[job_id].update({"progress": 15, "message": "Trimming clip..."})
            trim_cmd = [
                "ffmpeg", "-y",
                "-ss", start, "-to", end,
                "-i", src,
                "-c:v", "libx264", "-c:a", "aac",
                "-avoid_negative_ts", "make_zero",
                tmp
            ]
            subprocess.run(trim_cmd, capture_output=True, check=True)

            # Step 2 — Crop to format
            jobs[job_id].update({"progress": 35, "message": "Cropping to format..."})
            if fmt == "vertical":
                vf = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
            elif fmt == "square":
                vf = "scale=1080:1080:force_original_aspect_ratio=increase,crop=1080:1080"
            else:
                vf = "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2"

            cropped = os.path.join(OUTPUT_FOLDER, f"{job_id}_cropped.mp4")
            crop_cmd = [
                "ffmpeg", "-y", "-i", tmp,
                "-vf", vf,
                "-c:v", "libx264", "-c:a", "aac",
                cropped
            ]
            subprocess.run(crop_cmd, capture_output=True, check=True)

            # Step 3 — Captions (optional, uses Whisper if available)
            if captions and cap_style != "none":
                jobs[job_id].update({"progress": 55, "message": "Generating captions (this takes a minute)..."})
                srt_path = os.path.join(OUTPUT_FOLDER, f"{job_id}.srt")
                try:
                    whisper_cmd = ["whisper", cropped, "--output_format", "srt",
                                   "--output_dir", OUTPUT_FOLDER, "--model", "tiny"]
                    result = subprocess.run(whisper_cmd, capture_output=True, timeout=180)
                    # Whisper names the file after the input
                    whisper_out = os.path.join(OUTPUT_FOLDER, f"{job_id}_cropped.srt")
                    if os.path.exists(whisper_out):
                        os.rename(whisper_out, srt_path)
                except Exception:
                    srt_path = None  # Skip captions if Whisper fails

                if srt_path and os.path.exists(srt_path):
                    jobs[job_id].update({"progress": 75, "message": "Burning in captions..."})
                    # Style based on cap_style
                    if cap_style == "bold":
                        style = "FontName=Arial,FontSize=20,Bold=1,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,Outline=2,Alignment=10"
                    elif cap_style == "highlight":
                        style = "FontName=Arial,FontSize=16,Bold=1,PrimaryColour=&H0000FFFF,OutlineColour=&H00000000,Outline=2,Alignment=2"
                    else:
                        style = "FontName=Arial,FontSize=14,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,Outline=2,Alignment=2"

                    caption_cmd = [
                        "ffmpeg", "-y", "-i", cropped,
                        "-vf", f"subtitles={srt_path}:force_style='{style}'",
                        "-c:v", "libx264", "-c:a", "aac",
                        final
                    ]
                    r = subprocess.run(caption_cmd, capture_output=True)
                    if r.returncode != 0:
                        os.rename(cropped, final)  # fallback: no captions
                else:
                    os.rename(cropped, final)
            else:
                os.rename(cropped, final)

            # Cleanup
            for f_tmp in [tmp, cropped]:
                if os.path.exists(f_tmp):
                    os.remove(f_tmp)

            jobs[job_id].update({
                "status": "done",
                "progress": 100,
                "message": "Clip ready!",
                "output": f"{job_id}_clip.mp4"
            })

        except subprocess.CalledProcessError as e:
            jobs[job_id] = {"status": "error", "message": f"FFmpeg error: {e.stderr.decode()[-300:] if e.stderr else str(e)}"}
        except Exception as e:
            jobs[job_id] = {"status": "error", "message": str(e)}

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"job_id": job_id})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080, debug=False)
