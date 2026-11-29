"""Daily YouTube bot: script -> voice -> video -> upload."""
import json
import os
import subprocess
import time
from pathlib import Path

import requests

WORK = Path("output")
TOPICS = Path("topics.txt")
VOICE = os.getenv("VOICE") or "en-US-GuyNeural"
MODEL = os.getenv("GEMINI_MODEL") or "gemini-3.8-flash"
PRIVACY = os.getenv("PRIVACY") or "private"
MADE_FOR_KIDS = False  # change to True if your videos are made for children
CLIP_SECONDS = 10


def next_topic():
    lines = TOPICS.read_text(encoding="utf-8").splitlines()
    topics = [line.strip() for line in lines if line.strip()]
    if not topics:
        raise SystemExit("topics.txt is empty. Add new topics.")
    return topics[0], topics[1:]


def write_script(topic):
    from google import genai

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    prompt = f"""
Create an original, factual YouTube video in English about: {topic}

Return JSON with exactly these keys:
"title": string, under 90 characters, honest and interesting
"description": string, 2 to 4 sentences
"tags": list of up to 10 short strings
"keywords": list of 10 simple visual search phrases for stock footage
"script": string, about 1300 words of spoken narration only,
          with no headings, markdown or stage directions
"""
    models = [MODEL, "gemini-3.6-flash", "gemini-3.5-flash-lite"]
    last_error = None
    for attempt in range(4):
        for model in models:
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config={"response_mime_type": "application/json"},
                )
                data = json.loads(response.text)
                for key in ("title", "description", "tags",
                            "keywords", "script"):
                    if not data.get(key):
                        raise ValueError(f"Response is missing '{key}'")
                print("Script written with", model)
                return data
            except Exception as error:
                last_error = error
                print(f"{model} failed: {error}")
        if attempt < 3:
            wait = 60 * (attempt + 1)
            print(f"Waiting {wait} seconds, then trying again")
            time.sleep(wait)
    raise RuntimeError(f"Gemini failed after retries: {last_error}")


def make_voice(text, path):
    import edge_tts

    edge_tts.Communicate(text, VOICE).save_sync(str(path))


def duration_of(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        check=True, capture_output=True, text=True,
    )
    return float(result.stdout.strip())


def download_clips(keywords, wanted):
    per_keyword = max(3, wanted // len(keywords) + 1)
    seen, files = set(), []

    for word in keywords:
        reply = requests.get(
            "https://pixabay.com/api/videos/",
            params={"key": os.environ["PIXABAY_API_KEY"],
                    "q": word[:100], "per_page": per_keyword,
                    "safesearch": "true"},
            timeout=30,
        )
        if not reply.ok:
            # Do not print the URL: it contains the API key.
            raise RuntimeError(
                f"Pixabay error {reply.status_code}: {reply.text[:200]}")

        added = 0
        for video in reply.json().get("hits", []):
            if (video["id"] in seen or len(files) >= wanted
                    or added >= per_keyword):
                continue
            options = [f for f in video["videos"].values()
                       if f.get("url")
                       and (f.get("width") or 0) >= 1280
                       and f["width"] > (f.get("height") or 0)]
            if not options:
                continue
            best = min(options, key=lambda f: f["width"])
            path = WORK / f"raw_{video['id']}.mp4"
            with requests.get(best["url"], stream=True, timeout=120) as r:
                r.raise_for_status()
                with open(path, "wb") as out:
                    for chunk in r.iter_content(1024 * 1024):
                        out.write(chunk)
            seen.add(video["id"])
            files.append(path)
            added += 1

    if not files:
        raise RuntimeError("No video clips found on Pixabay")
    return files


def render(raw_clips, voice, final):
    clips = []
    for i, raw in enumerate(raw_clips):
        clip = WORK / f"clip_{i:03}.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw),
             "-t", str(CLIP_SECONDS), "-an",
             "-vf", "scale=1280:720:force_original_aspect_ratio=increase,"
                    "crop=1280:720,fps=30,setsar=1",
             "-c:v", "libx264", "-preset", "veryfast",
             "-pix_fmt", "yuv420p", str(clip)],
            check=True,
        )
        clips.append(clip)

    total = duration_of(voice)
    playlist, length, i = [], 0.0, 0
    while length < total:
        clip = clips[i % len(clips)]
        playlist.append(f"file '{clip.name}'")
        length += duration_of(clip)
        i += 1
    list_file = WORK / "list.txt"
    list_file.write_text("\n".join(playlist), encoding="utf-8")

    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-f", "concat", "-safe", "0", "-i", str(list_file),
         "-i", str(voice), "-map", "0:v", "-map", "1:a",
         "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
         "-t", f"{total:.2f}", "-movflags", "+faststart", str(final)],
        check=True,
    )


def upload(data, video):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    creds = Credentials(
        token=None,
        refresh_token=os.environ["YT_REFRESH_TOKEN"],
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        token_uri="https://oauth2.googleapis.com/token",
    )
    youtube = build("youtube", "v3", credentials=creds)
    body = {
        "snippet": {
            "title": data["title"][:100],
            "description": data["description"]
                           + "\n\nStock footage: Pixabay (pixabay.com)",
            "tags": data["tags"][:10],
            "categoryId": "27",
        },
        "status": {
            "privacyStatus": PRIVACY,
            "selfDeclaredMadeForKids": MADE_FOR_KIDS,
            "containsSyntheticMedia": True,
        },
    }
    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=MediaFileUpload(str(video), chunksize=8 * 1024 * 1024,
                                   resumable=True),
    )
    response = None
    while response is None:
        _, response = request.next_chunk(num_retries=3)
    print("Uploaded: https://youtu.be/" + response["id"])


def main():
    WORK.mkdir(exist_ok=True)
    topic, remaining = next_topic()
    print("Topic:", topic)

    data = write_script(topic)
    (WORK / "video_info.json").write_text(
        json.dumps(data, indent=2), encoding="utf-8")

    voice = WORK / "voice.mp3"
    make_voice(data["script"], voice)
    seconds = duration_of(voice)
    print(f"Voice length: {seconds / 60:.1f} minutes")

    wanted = min(40, int(seconds // CLIP_SECONDS) + 1)
    final = WORK / "final.mp4"
    render(download_clips(data["keywords"], wanted), voice, final)
    print("Video created:", final)

    if os.getenv("YT_REFRESH_TOKEN"):
        upload(data, final)
        TOPICS.write_text("\n".join(remaining) + "\n", encoding="utf-8")
    else:
        print("No YouTube token yet, so upload was skipped.")


if __name__ == "__main__":
    main()
