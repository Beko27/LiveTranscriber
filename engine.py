"""Audio capture + speech recognition for Live Transcriber (no UI code here).

Captures what the PC is playing (WASAPI loopback of an output device, never
the microphone) and transcribes it locally with faster-whisper.
"""
import json
import logging
import os
import queue
import site
import sys
import threading
import time
import types
from pathlib import Path

import numpy as np

try:
    import av  # noqa: F401
except ImportError:
    # faster-whisper imports PyAV to decode audio *files*. We only ever feed it
    # raw samples, so the built app leaves PyAV out (saves ~70 MB).
    sys.modules["av"] = types.ModuleType("av")

APP_NAME = "LiveTranscriber"
FROZEN = getattr(sys, "frozen", False)
RES_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
DATA_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / APP_NAME
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = DATA_DIR / "config.json"
LOG_PATH = DATA_DIR / "log.txt"

RATE = 16000

DEFAULTS = {
    # recognition
    "model": "large-v3-turbo",   # small / medium / large-v3-turbo
    "device": "auto",            # auto / cuda / cpu
    "language": "en",            # language code, or None to auto-detect
    "task": "transcribe",        # or "translate" (to English)
    "audio_device": None,        # output device name, None = default speakers
    "start_on_launch": False,    # False = app opens idle; press play to start
    # look
    "font_size": 20,
    "max_lines": 3,
    "width": 980,
    "opacity": 0.86,
    "auto_clear_seconds": 8,
    "pos": None,                 # [centre x, bottom y] of the caption bar
    "history_size": None,        # [width, height] of the full-transcript window
    "summary_size": None,        # [width, height] of the summary window
    "summary_model": "qwen2.5:7b",               # local AI (Ollama) used for meeting summaries
    "ollama_url": "http://127.0.0.1:11434",
}

# Tuning
SILENCE_RMS = 0.0015     # below this a chunk counts as silence
END_OF_SPEECH = 0.6      # seconds of silence that finish a caption
MAX_UTTERANCE = 12.0     # force a cut after this many seconds of nonstop speech
PARTIAL_EVERY = 0.1      # minimum gap between live updates (the decode itself is the real limit)
MIN_AUDIO = 0.3          # don't transcribe less than this
WINDOW_SOFT = 4.0        # above this many seconds, lock in finished phrases so each decode stays short
PRE_ROLL = 0.3           # audio kept from before speech started
NOISE_ONLY_LIMIT = 3.0   # seconds of sound-without-speech to keep around
DEVICE_CHECK_EVERY = 2.0  # seconds between looks at which output device Windows uses

# Windowed apps have no console; libraries that print would crash.
for _name in ("stdout", "stderr"):
    if getattr(sys, _name) is None:
        setattr(sys, _name, open(os.devnull, "w"))
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")

logging.basicConfig(
    filename=LOG_PATH,
    level=logging.WARNING,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("transcriber")
log.setLevel(logging.INFO)


def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            cfg.update({k: v for k, v in saved.items() if k in DEFAULTS})
        except Exception:
            log.exception("config.json is invalid, using defaults")
    return cfg


def save_config(cfg):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        log.exception("could not save config")


MODEL_FILES = ["config.json", "preprocessor_config.json", "model.bin", "tokenizer.json", "vocabulary.*"]


def model_path_if_downloaded(name):
    from faster_whisper.utils import download_model
    try:
        path = download_model(name, local_files_only=True)
    except Exception:
        return None
    return path if (Path(path) / "model.bin").exists() else None   # None if a download was cut short


def downloaded_models(names):
    """{model name: bytes on disk} for the given models that are in the cache."""
    from faster_whisper.utils import _MODELS
    from huggingface_hub import scan_cache_dir
    try:
        repos = {r.repo_id: r for r in scan_cache_dir().repos}
    except Exception:
        return {}
    return {n: repos[_MODELS[n]].size_on_disk for n in names if _MODELS.get(n) in repos}


def delete_models(names):
    from faster_whisper.utils import _MODELS
    from huggingface_hub import scan_cache_dir
    info = scan_cache_dir()
    wanted = {_MODELS[n] for n in names}
    hashes = [rev.commit_hash for repo in info.repos if repo.repo_id in wanted for rev in repo.revisions]
    if hashes:
        info.delete_revisions(*hashes).execute()


def add_cuda_dlls():
    """Make the bundled cuBLAS DLLs visible to ctranslate2."""
    roots = [RES_DIR] if FROZEN else [Path(p) for p in site.getsitepackages()]
    for root in roots:
        for bin_dir in (root / "nvidia").glob("*/bin"):
            os.add_dll_directory(str(bin_dir))
            os.environ["PATH"] = f"{bin_dir};{os.environ['PATH']}"


_com = threading.local()


def default_output_id():
    """Windows' id of the current default playback device (what 'speakers' means right now).
    Asked straight from Windows so a change is seen at once; PortAudio only lists devices at start-up."""
    import ctypes
    from ctypes import POINTER, byref, c_uint, c_void_p, c_wchar_p

    class GUID(ctypes.Structure):
        _fields_ = [("a", ctypes.c_ulong), ("b", ctypes.c_ushort), ("c", ctypes.c_ushort), ("d", ctypes.c_ubyte * 8)]

    if not getattr(_com, "ready", False):
        ctypes.windll.ole32.CoInitializeEx(None, 0)    # once per thread; a different mode already set is fine
        _com.ready = True
    ole32 = ctypes.OleDLL("ole32")
    ole32.CoTaskMemFree.argtypes = [c_void_p]
    clsid, iid = GUID(), GUID()
    ole32.CLSIDFromString("{BCDE0395-E52F-467C-8E3D-C4579291692E}", byref(clsid))   # MMDeviceEnumerator
    ole32.IIDFromString("{A95664D2-9614-4F35-A746-DE8DB63617E6}", byref(iid))       # IMMDeviceEnumerator
    enumerator = c_void_p()
    ole32.CoCreateInstance(byref(clsid), None, 1, byref(iid), byref(enumerator))

    def method(obj, index, *argtypes):
        table = ctypes.cast(ctypes.cast(obj, POINTER(c_void_p))[0], POINTER(c_void_p))
        return ctypes.WINFUNCTYPE(ctypes.HRESULT, c_void_p, *argtypes)(table[index])

    device = c_void_p()
    try:
        method(enumerator, 4, c_uint, c_uint, POINTER(c_void_p))(enumerator, 0, 0, byref(device))   # eRender, eConsole
        wide = c_wchar_p()
        method(device, 5, POINTER(c_wchar_p))(device, byref(wide))                                  # GetId
        value = wide.value
        ole32.CoTaskMemFree(ctypes.cast(wide, c_void_p))
        method(device, 2)(device)                                                                   # Release
        return value
    finally:
        method(enumerator, 2)(enumerator)


def list_output_devices():
    """Names of the output devices whose audio can be captioned."""
    import pyaudiowpatch as pyaudio

    pa = pyaudio.PyAudio()
    try:
        return [d["name"].replace(" [Loopback]", "") for d in pa.get_loopback_device_info_generator()]
    except Exception:
        log.exception("could not list audio devices")
        return []
    finally:
        pa.terminate()


def effective_model(cfg):
    # large-v3-turbo was not trained to translate; medium does it properly.
    if cfg["task"] == "translate" and "turbo" in cfg["model"]:
        return "medium"
    return cfg["model"]


class Engine(threading.Thread):
    """emit(kind, text) is called from this thread with kind in:
    'loading' (message), 'download' ("bytes done|bytes total"),
    'listening' (device name), 'error' (message),
    'partial' (live guess for the current sentence), 'final' (finished sentence)."""

    def __init__(self, cfg, emit):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.emit = emit
        self.audio_q = queue.Queue()
        self.stop_flag = threading.Event()
        self.paused = threading.Event()
        self.model = None
        self._tail = None            # last words locked in mid-speech (see _trim_overlap)

    # ---- model -----------------------------------------------------------
    def fetch_model(self, name):
        """Path of the model on disk, downloading it (with progress) if needed."""
        path = model_path_if_downloaded(name)
        if path:
            return path

        import huggingface_hub
        from faster_whisper.utils import _MODELS
        from tqdm import tqdm

        emit = self.emit
        emit("download", "0|0")
        sink = open(os.devnull, "w")

        # Ask for the full size first; the library only learns it file by file.
        grand_total = 0
        try:
            from fnmatch import fnmatch
            files = huggingface_hub.HfApi().model_info(_MODELS[name], files_metadata=True).siblings
            grand_total = sum(f.size or 0 for f in files if any(fnmatch(f.rfilename, p) for p in MODEL_FILES))
        except Exception:
            log.exception("could not get model size")

        seen = {"written": 0, "received": 0, "total": 0, "last_emit": 0.0}

        class Progress(tqdm):
            # huggingface_hub drives several bars. "Reconstructing" counts bytes
            # written to disk (in big steps); "Downloading bytes" counts bytes
            # off the network (smooth). Report whichever is further along.
            def __init__(self, *args, **kwargs):
                desc = str(kwargs.get("desc", ""))
                self.role = ("written" if desc.startswith("Reconstructing")
                             else "received" if desc.startswith("Downloading bytes") else None)
                kwargs["file"] = sink
                super().__init__(*args, **kwargs)

            def update(self, n=1):
                result = super().update(n)
                if self.role:
                    seen[self.role] = int(self.n)
                    if self.role == "written":
                        seen["total"] = int(self.total or 0)
                    total = grand_total or seen["total"]
                    now = time.monotonic()
                    if total and now - seen["last_emit"] > 0.2:
                        seen["last_emit"] = now
                        emit("download", f"{min(max(seen['written'], seen['received']), total)}|{total}")
                return result

        return huggingface_hub.snapshot_download(_MODELS[name], allow_patterns=MODEL_FILES, tqdm_class=Progress)

    def load_model(self):
        from faster_whisper import WhisperModel

        name = effective_model(self.cfg)
        attempts = []
        if self.cfg["device"] in ("auto", "cuda"):
            attempts.append((name, "cuda", "float16"))
        if self.cfg["device"] in ("auto", "cpu"):
            # Big models are too slow for live captions on a CPU.
            cpu_name = name if self.cfg["device"] == "cpu" else "small"
            attempts.append((cpu_name, "cpu", "int8"))

        warmup = np.random.default_rng(0).normal(0, 0.01, RATE).astype(np.float32)
        for model_name, device, compute in attempts:
            if self.stop_flag.is_set():
                return
            try:
                path = self.fetch_model(model_name)
                if self.stop_flag.is_set():
                    return
                self.emit("loading", "Loading speech model…")
                model = WhisperModel(path, device=device, compute_type=compute)
                # CUDA DLL problems only show up on first use, so use it once.
                list(model.transcribe(warmup, language="en", beam_size=1)[0])
                log.info("model %s loaded on %s (%s)", model_name, device, compute)
                self.model = model
                return
            except Exception:
                log.exception("could not load %s on %s", model_name, device)
        raise RuntimeError("Could not load the speech model")

    # ---- audio -----------------------------------------------------------
    def open_audio(self):
        import pyaudiowpatch as pyaudio
        import soxr

        pa = pyaudio.PyAudio()
        wanted = self.cfg.get("audio_device")
        dev = None
        if wanted:
            for d in pa.get_loopback_device_info_generator():
                if wanted.lower() in d["name"].lower():
                    dev = d
                    break
        if dev is None:
            dev = pa.get_default_wasapi_loopback()

        channels = dev["maxInputChannels"]
        rate = int(dev["defaultSampleRate"])
        resampler = soxr.ResampleStream(rate, RATE, 1, dtype="float32")

        def callback(data, frame_count, time_info, status):
            pcm = np.frombuffer(data, dtype=np.int16).reshape(-1, channels)
            mono = pcm.mean(axis=1).astype(np.float32) / 32768.0
            self.audio_q.put(resampler.resample_chunk(mono))
            return (None, pyaudio.paContinue)

        stream = pa.open(
            format=pyaudio.paInt16,
            channels=channels,
            rate=rate,
            input=True,
            input_device_index=dev["index"],
            frames_per_buffer=rate // 20,
            stream_callback=callback,
        )
        log.info("capturing %s (%d Hz, %d ch)", dev["name"], rate, channels)
        return pa, stream, dev["name"].replace(" [Loopback]", "")

    @staticmethod
    def _default_id():
        try:
            return default_output_id()
        except Exception:
            log.exception("could not read the default audio device")
            return None

    # ---- transcription ---------------------------------------------------
    def transcribe(self, audio, final):
        extra = {} if final else {"temperature": 0.0}   # one greedy pass: no slow retries
        segments, _ = self.model.transcribe(
            audio,
            language=self.cfg["language"],
            task=self.cfg["task"],
            beam_size=3 if final else 1,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 300},
            condition_on_previous_text=False,
            **extra,
        )
        return [s for s in segments
                if s.no_speech_prob < 0.6 and any(ch.isalnum() for ch in s.text)]

    @staticmethod
    def join_text(segments):
        return " ".join(s.text.strip() for s in segments).strip()

    # When a phrase is locked in mid-speech, the next decode can start a word or two
    # early (timestamps are not exact). Drop that repeat so the caption never stutters.
    @staticmethod
    def _norm(word):
        return "".join(ch for ch in word.lower() if ch.isalnum())

    def _trim_overlap(self, text):
        if not self._tail or not text:
            return text
        words = text.split()
        for n in range(min(4, len(self._tail), len(words)), 0, -1):
            if [self._norm(w) for w in words[:n]] == self._tail[-n:]:
                return " ".join(words[n:])
        return text

    def _final(self, text, mid_speech):
        text = self._trim_overlap(text)
        if not mid_speech:
            self._tail = None
        else:
            words = [self._norm(w) for w in text.split()]
            if words:
                self._tail = words[-4:]
        self.emit("final", text)

    def _partial(self, text):
        self.emit("partial", self._trim_overlap(text))

    def run(self):
        try:
            self.load_model()
            if self.stop_flag.is_set():
                return
            pa, stream, dev_name = self.open_audio()
        except Exception as e:
            log.exception("startup failed")
            self.emit("error", str(e) or "Could not start")
            return
        self.emit("listening", dev_name)
        follow_default = not self.cfg.get("audio_device")      # "default speakers" follows Windows
        device_id = self._default_id() if follow_default else None
        last_check = time.monotonic()

        empty = np.zeros(0, dtype=np.float32)
        buf = empty
        has_voice = False
        dirty = False                  # speech heard that no decode has covered yet
        last_voice = 0.0
        last_decode = 0.0
        shown = ""                     # live text currently on screen for this buffer

        while not self.stop_flag.is_set():
            if follow_default and time.monotonic() - last_check > DEVICE_CHECK_EVERY:
                last_check = time.monotonic()
                current = self._default_id()
                if current and current != device_id:
                    # Headphones plugged in / output changed in Windows: follow it.
                    try:
                        stream.stop_stream()
                        stream.close()
                        pa.terminate()
                        stream = None
                        while not self.audio_q.empty():
                            self.audio_q.get_nowait()
                        pa, stream, dev_name = self.open_audio()
                        device_id = current
                        buf, has_voice, dirty, shown, self._tail = empty, False, False, "", None
                        self.emit("switched", dev_name)
                        self.emit("listening", dev_name)
                    except Exception:
                        log.exception("could not switch audio device")
                        self.emit("error", "Could not switch to the new audio device")
                        last_check = time.monotonic() - DEVICE_CHECK_EVERY + 1.0     # try again soon

            # Loopback delivers nothing while the PC is silent, hence the timeout.
            chunks = []
            try:
                chunks.append(self.audio_q.get(timeout=0.1))
                while True:
                    chunks.append(self.audio_q.get_nowait())
            except queue.Empty:
                pass

            if self.paused.is_set():
                buf, has_voice, dirty = empty, False, False
                continue

            now = time.monotonic()
            if chunks:
                for c in chunks:
                    if c.size and float(np.sqrt(np.mean(c * c))) > SILENCE_RMS:
                        has_voice = True
                        dirty = True
                        last_voice = now
                buf = np.concatenate([buf, *chunks])

            silence = now - last_voice
            seconds = buf.size / RATE

            if not has_voice:
                buf = buf[-int(PRE_ROLL * RATE):]
                continue

            try:
                if silence > END_OF_SPEECH or seconds > MAX_UTTERANCE:
                    forced = silence <= END_OF_SPEECH
                    if not forced and not dirty:
                        # Speech is already on screen as live text: keep that exact text.
                        # Decoding again would only delay it and make the words jump.
                        text, buf, has_voice = shown, empty, False
                    else:
                        segs = self.transcribe(buf, final=True) if seconds >= MIN_AUDIO else []
                        if forced and len(segs) > 1:
                            # Mid-speech cut: keep the unfinished last segment for next time.
                            keep_from = int(segs[-1].start * RATE)
                            text = self.join_text(segs[:-1])
                            buf = buf[keep_from:]
                            dirty = True
                        else:
                            text = self.join_text(segs)
                            buf = buf[-int(PRE_ROLL * RATE):] if forced else empty
                            has_voice = forced
                            dirty = False
                    self._final(text, mid_speech=forced)
                    shown = ""
                    last_decode = time.monotonic()
                elif dirty and seconds >= MIN_AUDIO and now - last_decode > PARTIAL_EVERY:
                    dirty = False
                    segs = self.transcribe(buf, final=False)
                    if not segs:
                        # Sound but no speech (music, a game): don't let it pile up.
                        if seconds > NOISE_ONLY_LIMIT:
                            buf = buf[-int(PRE_ROLL * RATE):]
                        shown = ""
                        self.emit("partial", "")
                    elif seconds - segs[-1].end > END_OF_SPEECH:
                        # The talking stopped although other sound carries on, so
                        # the silence test above never fires. Finish the sentence here.
                        cut = min(buf.size, int((segs[-1].end + 0.2) * RATE))
                        buf = buf[cut:]
                        shown = ""
                        self._final(self.join_text(segs), mid_speech=False)
                    elif len(segs) > 1 and seconds > WINDOW_SOFT and segs[-1].start > 1.0:
                        # Earlier phrases are settled: lock them in and keep decoding
                        # only the newest one, so the delay does not grow with the buffer.
                        keep_from = int(max(0.0, segs[-1].start - 0.15) * RATE)
                        buf = buf[keep_from:]
                        self._final(self.join_text(segs[:-1]), mid_speech=True)
                        shown = self.join_text(self.transcribe(buf, final=False))
                        self._partial(shown)             # no gap where the newest words vanish
                    else:
                        shown = self.join_text(segs)
                        self._partial(shown)
                    last_decode = time.monotonic()
            except Exception:
                log.exception("transcription failed")
                buf, has_voice = empty, False

        try:
            if stream:
                stream.stop_stream()
                stream.close()
            pa.terminate()
        except Exception:
            log.exception("audio shutdown failed")
        self.model = None
