#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""
meeting_demo.py - route what was said in a meeting.

Synthesizes a short budget meeting with text-to-speech (or uses your own WAV file),
transcribes it with Whisper, then asks a collection.router to summarize the transcript.
Speech endpoints are not routable, so the script calls them directly; only the
summary request goes through the router. Set LEMONADE_URL to target another server.

Examples:
  python meeting_demo.py --router user.Laren-PII-Guard
  python meeting_demo.py --router user.Laren-Router --audio my-meeting.wav
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

BASE = os.environ.get("LEMONADE_URL", "http://localhost:13305").rstrip("/") + "/api/v1"


def send(req, timeout):
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            body = json.loads(body).get("error", {}).get("message", body)
        except (ValueError, AttributeError):
            pass
        sys.exit(f"  ! Lemonade returned HTTP {e.code} for {req.full_url}: {body}")
    except urllib.error.URLError as e:
        sys.exit(f"  ! Cannot reach Lemonade at {BASE}: {e.reason}")


def post_json(path, body, timeout=900):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with send(req, timeout) as r:
        ctype = r.headers.get("Content-Type", "")
        raw = r.read()
        return json.loads(raw) if "json" in ctype else raw


def post_multipart(path, fields, file_field, filename, file_bytes, timeout=900):
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
                 f"filename=\"{filename}\"\r\nContent-Type: audio/wav\r\n\r\n".encode())
    parts.append(file_bytes + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(BASE + path, data=b"".join(parts), method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with send(req, timeout) as r:
        return json.loads(r.read())


def routed_chat(router, content, max_tokens=600):
    t0 = time.time()
    resp = post_json("/chat/completions", {
        "model": router, "route_trace": True, "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": content}]})
    d = resp.get("x_lemonade_route", {})
    msg = resp["choices"][0]["message"]
    # Use only the final answer; a thinking model that ran out of tokens leaves content empty.
    text = (msg.get("content") or "").strip()
    print(f"  -> routed to {d.get('route_to')}  (rule: {d.get('matched_rule') or 'default'}, "
          f"{time.time() - t0:.1f}s)")
    if d.get("outputs"):
        print(f"     outputs: {json.dumps(d['outputs'])}")
    return text


MEETING = ("Okay, quick budget sync. Priya, we approved the Series A hiring plan. "
           "Marcus wants to bring Jordan Lee up to one hundred ninety thousand to match the "
           "competing offer, plus a point two percent equity refresh. "
           "Action item: Priya updates the comp sheet by Friday, Alex signs off on Monday.")


def run(a):
    print("Meeting recording -> transcript -> router")
    if a.audio:
        wav_path = a.audio
        print(f"  [1/3] Using your recording {wav_path}")
    else:
        wav_path = os.path.join(a.workdir, "meeting.wav")
        print(f"  [1/3] Text-to-speech with {a.tts_model} -> {wav_path}")
        audio = post_json("/audio/speech", {"model": a.tts_model, "input": MEETING,
                                            "voice": a.voice, "response_format": "wav"})
        with open(wav_path, "wb") as f:
            f.write(audio)
    print(f"  [2/3] Transcribing with {a.stt_model}")
    with open(wav_path, "rb") as f:
        tr = post_multipart("/audio/transcriptions", {"model": a.stt_model}, "file", "meeting.wav", f.read())
    transcript = " ".join(tr.get("text", "").split())
    print(f"     transcript: {transcript[:160]}...")
    # Whisper on the NPU and the FLM decision models cannot share the NPU, so free it
    # before the router asks its d3 questions (otherwise: 409 router_residency_conflict).
    post_json("/unload", {"model_name": a.stt_model})
    print(f"     unloaded {a.stt_model} to free the NPU for the router's decision model")
    print("  [3/3] Summarizing the transcript through the router")
    print(routed_chat(a.router, "Summarize this meeting into decisions and action items "
                                "(owner, task, due date):\n\n" + transcript))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--router", default="user.Laren-Router")
    ap.add_argument("--audio", help="transcribe this WAV file instead of synthesizing the sample meeting")
    ap.add_argument("--tts-model", default="kokoro-v1")
    ap.add_argument("--voice", default="af_sky")
    ap.add_argument("--stt-model", default="Whisper-Large-v3-Turbo")
    ap.add_argument("--workdir", default=os.getcwd())
    a = ap.parse_args()
    run(a)


if __name__ == "__main__":
    sys.exit(main())
