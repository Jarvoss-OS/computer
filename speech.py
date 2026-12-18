#!/usr/bin/env python3
"""Jarvoss local speech: a loopback-only speech service for the browser or desktop interface.

Speech to text and text to speech run on this computer. The service starts small, loads a speech model only when a request needs it and drops it
after an idle period. It opens no outbound connection while serving; the single explicit `install` command is the only thing that downloads anything.

  python apps/computer/speech.py serve            # http://127.0.0.1:8765
  python apps/computer/speech.py health           # what is ready, what is missing
  python apps/computer/speech.py install          # pip install faster-whisper piper-tts, then fetch a Piper voice (needs internet, once)

Speech to text backends, best first: whisper.cpp server (JARVOSS_WHISPER_SERVER + JARVOSS_WHISPER_MODEL), faster-whisper (local files only), and
PocketSphinx (small bundled model, much lower accuracy, works with no download). Text to speech: Piper, eSpeak NG, or macOS `say`.
"""
import argparse
import email
import email.policy
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

HOME = Path(os.environ.get("JARVOSS_SPEECH_HOME", Path.home() / ".jarvoss" / "speech"))
MAX_BODY = 12 * 1024 * 1024          # about six minutes of 16 kHz mono audio
MAX_TEXT = 1000
DEFAULT_PORT = 8765
IDLE_SECONDS = 300
PIPER_VOICE = "en_US-lessac-medium"
PIPER_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/"


def multipart_file(ctype, raw):
    """The bytes of the part named `file` in a multipart/form-data body (what a browser or whisper.cpp client sends)."""
    msg = email.message_from_bytes(f"Content-Type: {ctype}\r\n\r\n".encode() + raw, policy=email.policy.HTTP)
    for part in msg.iter_parts() if msg.is_multipart() else []:
        if part.get_param("name", header="content-disposition") == "file":
            return part.get_payload(decode=True)
    raise ValueError("Send the audio as a form field named file.")


def which(name):
    return shutil.which(name)


def read_wav(data):
    """16-bit mono PCM and its sample rate from WAV bytes. Anything else is refused with a plain reason."""
    try:
        with wave.open(io.BytesIO(data)) as w:
            if w.getsampwidth() != 2 or w.getnchannels() != 1:
                raise ValueError("Send 16-bit mono WAV audio.")
            return w.readframes(w.getnframes()), w.getframerate()
    except wave.Error:
        raise ValueError("That is not WAV audio.")


def to_16k(pcm, rate):
    """Linear resample of 16-bit mono PCM to 16 kHz (the recogniser's rate), so any WAV a browser or TTS engine produces is accepted."""
    import array
    if rate == 16000:
        return pcm
    src = array.array("h")
    src.frombytes(pcm)
    n = max(1, round(len(src) * 16000 / rate))
    out = array.array("h", [0]) * n
    step = rate / 16000
    for i in range(n):
        p = i * step
        a = int(p)
        b = min(a + 1, len(src) - 1)
        f = p - a
        out[i] = int(src[min(a, len(src) - 1)] * (1 - f) + src[b] * f)
    return out.tobytes()


class SphinxBackend:
    name, quality = "pocketsphinx", "basic"

    def __init__(self):
        self.decoder = None

    def available(self):
        try:
            import pocketsphinx  # noqa: F401
            return True
        except Exception:
            return False

    def loaded(self):
        return self.decoder is not None

    def unload(self):
        self.decoder = None

    def transcribe(self, data):
        pcm, rate = read_wav(data)
        pcm = to_16k(pcm, rate)
        if self.decoder is None:
            from pocketsphinx import Decoder
            self.decoder = Decoder(samprate=16000, loglevel="FATAL")
        self.decoder.start_utt()
        self.decoder.process_raw(pcm, False, True)
        self.decoder.end_utt()
        hyp = self.decoder.hyp()
        return (hyp.hypstr if hyp else "").strip()


class FasterWhisperBackend:
    name, quality = "faster-whisper", "good"

    def __init__(self, model="base.en", allow_download=False):
        self.model_name, self.model, self.allow_download = model, None, allow_download

    def available(self):
        try:
            import faster_whisper  # noqa: F401
        except Exception:
            return False
        return self.allow_download or self.cached()

    def cached(self):
        root = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface")) / "hub"
        return any(root.glob(f"models--*faster-whisper-{self.model_name}*/snapshots/*")) if root.exists() else False

    def loaded(self):
        return self.model is not None

    def unload(self):
        self.model = None

    def transcribe(self, data):
        if self.model is None:
            from faster_whisper import WhisperModel
            self.model = WhisperModel(self.model_name, device="cpu", compute_type="int8", local_files_only=not self.allow_download)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            f.write(data)
        try:
            segments, _ = self.model.transcribe(f.name, language="en", vad_filter=False)
            return " ".join(s.text.strip() for s in segments).strip()
        finally:
            os.unlink(f.name)


class WhisperCppBackend:
    """whisper.cpp's own server, started when first needed and stopped when idle. The binary and model are the person's own files."""
    name, quality = "whisper.cpp", "good"

    def __init__(self, binary=None, model=None, popen=subprocess.Popen, opener=None):
        self.binary = binary or os.environ.get("JARVOSS_WHISPER_SERVER") or which("whisper-server")
        self.model = model or os.environ.get("JARVOSS_WHISPER_MODEL")
        self.proc, self.port, self.popen, self.opener = None, None, popen, opener

    def available(self):
        return bool(self.binary and Path(self.binary).exists() and self.model and Path(self.model).exists())

    def loaded(self):
        return self.proc is not None and self.proc.poll() is None

    def unload(self):
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except Exception:
                self.proc.kill()
        self.proc = None

    def _start(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.proc = self.popen([self.binary, "-m", self.model, "--host", "127.0.0.1", "--port", str(self.port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                return
            except OSError:
                if self.proc.poll() is not None:
                    break
                time.sleep(0.1)
        self.unload()
        raise RuntimeError("whisper.cpp did not start.")

    def transcribe(self, data):
        import http.client
        if not self.loaded():
            self._start()
        boundary = "jarvossboundary"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode() + data + \
            (f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"response_format\"\r\n\r\njson\r\n--{boundary}--\r\n").encode()
        c = (self.opener or http.client.HTTPConnection)("127.0.0.1", self.port, timeout=120)
        c.request("POST", "/inference", body, {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        r = c.getresponse()
        out = r.read()
        if r.status != 200:
            raise RuntimeError("whisper.cpp could not transcribe that.")
        return str(json.loads(out).get("text", "")).strip()


class Synth:
    """Text to WAV bytes with the first engine found: Piper, eSpeak NG, macOS say."""

    def __init__(self, run=subprocess.run):
        self.run = run

    def engine(self):
        voice = HOME / f"{PIPER_VOICE}.onnx"
        if which("piper") and voice.exists():
            return "piper"
        if which("espeak-ng"):
            return "espeak-ng"
        if sys.platform == "darwin" and which("say"):
            return "say"
        return None

    def speak(self, text, speed=1.0):
        eng = self.engine()
        if not eng:
            raise RuntimeError("No local text-to-speech engine is installed.")
        speed = min(2.0, max(0.5, float(speed or 1)))
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out.wav"
            if eng == "piper":
                self.run(["piper", "--model", str(HOME / f"{PIPER_VOICE}.onnx"), "--length_scale", f"{1 / speed:.2f}", "--output_file", str(out)], input=text.encode(), check=True, capture_output=True, timeout=60)
            elif eng == "espeak-ng":
                self.run(["espeak-ng", "-v", "en-us", "-s", str(int(165 * speed)), "-w", str(out), "--", text], check=True, capture_output=True, timeout=60)
            else:
                self.run(["say", "-r", str(int(190 * speed)), "-o", str(out), "--data-format=LEI16@22050", "--", text], check=True, capture_output=True, timeout=60)
            return out.read_bytes()


class Speech:
    def __init__(self, stt=None, synth=None, idle=IDLE_SECONDS, clock=time.monotonic):
        self.stt_candidates = stt if stt is not None else [WhisperCppBackend(), FasterWhisperBackend(), SphinxBackend()]
        self.synth, self.idle, self.clock, self.last = synth or Synth(), idle, clock, clock()
        self.lock = threading.Lock()

    def stt(self):
        return next((b for b in self.stt_candidates if b.available()), None)

    def health(self):
        s, eng = self.stt(), self.synth.engine()
        missing = []
        if s is None:
            missing.append("speech recognition")
        elif s.quality == "basic":
            missing.append("a better recogniser (optional)")
        if eng is None:
            missing.append("text to speech")
        return {"ok": s is not None, "stt": {"backend": s.name if s else None, "quality": s.quality if s else None, "loaded": bool(s and s.loaded())},
                "tts": {"backend": eng}, "missing": missing, "install": None if not missing else "python apps/computer/speech.py install", "downloads": False}

    def transcribe(self, data):
        s = self.stt()
        if s is None:
            raise RuntimeError("No local speech recogniser is installed. Run: python apps/computer/speech.py install")
        with self.lock:
            self.last = self.clock()
            return s.transcribe(data)

    def speak(self, text, speed=1.0):
        text = (text or "").strip()
        if not text or len(text) > MAX_TEXT:
            raise ValueError("Send between 1 and 1000 characters.")
        with self.lock:
            self.last = self.clock()
        return self.synth.speak(text, speed)

    def sweep(self):
        """Drop loaded models after the idle period. Returns what was unloaded."""
        out = []
        with self.lock:
            if self.clock() - self.last >= self.idle:
                for b in self.stt_candidates:
                    if b.loaded():
                        b.unload()
                        out.append(b.name)
        return out


def origin_allowed(origin, allowed):
    """No Origin (a command-line client on this computer) is allowed; a browser page must be on the list."""
    if not origin:
        return True
    return origin.rstrip("/") in {a.rstrip("/") for a in allowed}


def handler(speech, allowed):
    class H(BaseHTTPRequestHandler):
        server_version = "JarvossSpeech"

        def log_message(self, *a):
            pass

        def _cors(self):
            o = self.headers.get("Origin")
            if o and origin_allowed(o, allowed):
                self.send_header("Access-Control-Allow-Origin", o)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Headers", "content-type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Private-Network", "true")

        def _send(self, code, body, ctype="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode()
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _guard(self):
            if not origin_allowed(self.headers.get("Origin"), allowed):
                self._send(403, {"error": "This page is not allowed to use local speech."})
                return False
            return True

        def do_OPTIONS(self):
            self._send(204 if origin_allowed(self.headers.get("Origin"), allowed) else 403, b"")

        def do_GET(self):
            if not self._guard():
                return
            if urlparse(self.path).path == "/health":
                return self._send(200, speech.health())
            self._send(404, {"error": "Not found"})

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                raise ValueError("Send audio under 12 MB.")
            return self.rfile.read(n)

        def do_POST(self):
            if not self._guard():
                return
            path = urlparse(self.path).path
            try:
                if path == "/inference":
                    ctype = self.headers.get("Content-Type", "")
                    raw = self._body()
                    if ctype.startswith("multipart/"):
                        raw = multipart_file(ctype, raw)
                    return self._send(200, {"text": speech.transcribe(raw)})
                if path == "/audio/speech":
                    b = json.loads(self._body() or b"{}")
                    return self._send(200, speech.speak(str(b.get("input", "")), b.get("speed", 1.0)), "audio/wav")
                self._send(404, {"error": "Not found"})
            except ValueError as e:
                self._send(400, {"error": str(e)})
            except Exception as e:
                self._send(503, {"error": str(e)})
    return H


def serve(port=DEFAULT_PORT, allowed=(), speech=None, idle_check=30):
    """Bound to 127.0.0.1 only. Returns the server so a caller can stop it."""
    speech = speech or Speech()
    server = ThreadingHTTPServer(("127.0.0.1", port), handler(speech, list(allowed)))
    stop = threading.Event()

    def sweeper():
        while not stop.wait(idle_check):
            speech.sweep()
    threading.Thread(target=sweeper, daemon=True).start()
    server.shutdown_extra = stop.set
    return server


def fetch_voice(dest=HOME, opener=None):
    """Download the Piper voice once. `opener(url)` returns bytes; injected in tests."""
    import urllib.request
    opener = opener or (lambda u: urllib.request.urlopen(u, timeout=120).read())
    dest.mkdir(parents=True, exist_ok=True)
    for ext in (".onnx", ".onnx.json"):
        target = dest / f"{PIPER_VOICE}{ext}"
        if not target.exists():
            data = opener(PIPER_BASE + f"{PIPER_VOICE}{ext}")
            if not data:
                raise RuntimeError("The voice download was empty.")
            tmp = target.with_suffix(target.suffix + ".part")
            tmp.write_bytes(data)
            tmp.replace(target)
    return dest


def install(run=subprocess.run, fetch=fetch_voice):
    print("Installing local speech (needs internet once): faster-whisper and Piper.")
    run([sys.executable, "-m", "pip", "install", "faster-whisper", "piper-tts"], check=True)
    fetch()
    print("Downloading the speech recognition model (about 150 MB) the first time it is used is a separate, explicit step:")
    print("  python apps/computer/speech.py install --model")
    return 0


def install_model(model="base.en"):
    from faster_whisper import WhisperModel
    WhisperModel(model, device="cpu", compute_type="int8", local_files_only=False)
    print(f"Model {model} is ready. Local speech now works with no internet.")


def main(argv=None):
    p = argparse.ArgumentParser(description="Jarvoss local speech service")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.add_argument("--origin", action="append", default=[], help="A Jarvoss page allowed to use this service (repeat). localhost:3001 is always allowed.")
    sub.add_parser("health")
    i = sub.add_parser("install")
    i.add_argument("--model", action="store_true", help="Download the speech recognition model now")
    a = p.parse_args(argv)
    if a.cmd == "health":
        print(json.dumps(Speech().health(), indent=2))
        return 0
    if a.cmd == "install":
        return (install_model() or 0) if a.model else install()
    allowed = ["http://localhost:3001", "http://127.0.0.1:3001", "http://localhost:3000", *a.origin, *filter(None, [os.environ.get("JARVOSS_URL")])]
    server = serve(a.port, allowed)
    print(f"Jarvoss local speech on http://127.0.0.1:{a.port} (health: /health)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
