"""Local GPU transcription with faster-whisper (matching Walnut's transcribe.py pipeline)."""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

SUFFIXES = (".txt", ".srt", ".words.json")
NO_AUDIO_MARKERS = (
    "does not contain any stream",
    "matches no streams",
    "output file is empty",
)
_DLL_HANDLES: list[object] = []


class NoAudio(Exception):
    """Raised when a media file has no decodable audio stream."""


class TranscriptionCancelled(Exception):
    """Raised when transcription is cancelled during shutdown."""


@dataclass(frozen=True)
class TranscriptionJob:
    recording_id: int
    path: str
    version: tuple[str, int, int]
    model_name: str = "large-v3-turbo"
    language: str = ""


def _creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def setup_cuda_dlls() -> list[str]:
    """Make bundled or pip-installed NVIDIA cuBLAS/cuDNN/nvrtc DLLs visible on Windows."""
    if os.name != "nt":
        return []
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent / "_internal"))
        candidates.append(meipass / "nvidia")
        candidates.append(Path(sys.executable).parent / "_internal" / "nvidia")
        candidates.append(Path(sys.executable).parent / "nvidia")
    candidates.append(Path(sys.prefix) / "Lib" / "site-packages" / "nvidia")

    added: list[str] = []
    seen: set[str] = set()
    current_path = os.environ.get("PATH", "")
    path_parts = {os.path.normcase(p) for p in current_path.split(os.pathsep) if p}

    for nvidia_root in candidates:
        if not nvidia_root.is_dir():
            continue
        for sub in sorted(nvidia_root.iterdir()):
            bin_dir = sub / "bin"
            if not bin_dir.is_dir():
                continue
            norm = os.path.normcase(str(bin_dir))
            if norm in seen:
                continue
            seen.add(norm)
            try:
                handle = os.add_dll_directory(str(bin_dir))
                _DLL_HANDLES.append(handle)
            except OSError:
                pass
            if norm not in path_parts:
                current_path = str(bin_dir) + os.pathsep + current_path
                path_parts.add(norm)
            added.append(str(bin_dir))
    if added:
        os.environ["PATH"] = current_path
    return added


def _bundled_tool(name: str) -> Path | None:
    exe_name = f"{name}.exe" if os.name == "nt" else name
    roots: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent / "_internal"))
        roots.extend([
            meipass / "ffmpeg" / exe_name,
            meipass / exe_name,
            Path(sys.executable).parent / "_internal" / "ffmpeg" / exe_name,
            Path(sys.executable).parent / "ffmpeg" / exe_name,
        ])
    for candidate in roots:
        if candidate.is_file():
            return candidate
    return None


def ffmpeg_exe() -> str:
    bundled = _bundled_tool("ffmpeg")
    if bundled is not None:
        return str(bundled)
    return shutil.which("ffmpeg") or (r"C:\ffmpeg\bin\ffmpeg.exe" if os.name == "nt" else "ffmpeg")


def ffprobe_exe() -> str:
    bundled = _bundled_tool("ffprobe")
    if bundled is not None:
        return str(bundled)
    found = shutil.which("ffprobe")
    if found:
        return found
    candidate = Path(ffmpeg_exe()).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    return str(candidate) if candidate.is_file() else "ffprobe"


def srt_time(t: float) -> str:
    if t < 0:
        t = 0.0
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def now_local_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def outputs_for(media: Path) -> dict[str, Path]:
    base = media.parent / media.stem
    return {suffix: Path(str(base) + suffix) for suffix in SUFFIXES}


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding=encoding) as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.25)
    finally:
        tmp.unlink(missing_ok=True)


def probe_media(media: Path) -> tuple[bool | None, float | None]:
    """Return (has_audio_stream or None if unknown, container_duration or None)."""
    cmd = [
        ffprobe_exe(), "-v", "error",
        "-show_entries", "stream=codec_type:format=duration",
        "-of", "json", str(media),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=120, creationflags=_creationflags())
        if proc.returncode != 0:
            return None, None
        info = json.loads(proc.stdout.decode("utf-8", errors="replace") or "{}")
    except Exception:
        return None, None
    streams = info.get("streams") or []
    has_audio = any(s.get("codec_type") == "audio" for s in streams) if streams else None
    duration = None
    try:
        raw_dur = (info.get("format") or {}).get("duration")
        if raw_dur is not None:
            duration = float(raw_dur)
    except (TypeError, ValueError):
        duration = None
    return has_audio, duration


def decode_audio_ffmpeg(media: Path, stopping: threading.Event | None = None):
    """Decode audio to 16 kHz mono float32 numpy array via ffmpeg."""
    import numpy as np

    cmd = [
        ffmpeg_exe(), "-nostdin", "-v", "error",
        "-i", str(media),
        "-vn", "-ac", "1", "-ar", "16000",
        "-f", "f32le", "pipe:1",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_creationflags(),
    )
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def _drain(stream, bucket: list[bytes]) -> None:
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                bucket.append(chunk)
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()
    try:
        while proc.poll() is None:
            if stopping is not None and stopping.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise TranscriptionCancelled("Transcription cancelled during shutdown.")
            time.sleep(0.1)
    finally:
        t_out.join(timeout=5)
        t_err.join(timeout=5)

    if stopping is not None and stopping.is_set():
        raise TranscriptionCancelled("Transcription cancelled during shutdown.")
    if proc.returncode != 0:
        err = b"".join(err_chunks).decode("utf-8", errors="replace").strip()
        low = err.lower()
        if any(marker in low for marker in NO_AUDIO_MARKERS):
            raise NoAudio(err)
        raise RuntimeError(f"ffmpeg decode failed: {err or f'exit {proc.returncode}'}")
    return np.frombuffer(b"".join(out_chunks), dtype=np.float32).copy()


def write_outputs(media: Path, outs: dict[str, Path], seg_list: list[dict], meta: dict) -> dict:
    speech = len(seg_list) > 0
    if meta.get("no_audio_stream"):
        txt = "[No audio track]\n"
    elif speech:
        txt = "\n".join(s["text"] for s in seg_list) + "\n"
    else:
        txt = "[No speech detected]\n"
    atomic_write_text(outs[".txt"], txt)

    srt_lines: list[str] = []
    for index, seg in enumerate(seg_list, 1):
        srt_lines.extend([str(index), f"{srt_time(seg['start'])} --> {srt_time(seg['end'])}", seg["text"], ""])
    atomic_write_text(outs[".srt"], "\n".join(srt_lines))

    st = media.stat()
    data = {
        "source": str(media),
        "source_size_bytes": st.st_size,
        "source_mtime": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime)),
    }
    data.update(meta)
    data.update({
        "speech_detected": speech,
        "segment_count": len(seg_list),
        "word_count": sum(len(s["words"]) for s in seg_list),
        "transcribed_at": now_local_iso(),
        "segments": seg_list,
    })
    atomic_write_text(outs[".words.json"], json.dumps(data, ensure_ascii=False, indent=2))
    return data


class TranscriptionEngine:
    """Lazy-loading faster-whisper engine with CUDA float16 and CPU int8 fallback."""

    def __init__(self, model_name: str = "large-v3-turbo", device_pref: str = "auto", compute_pref: str = ""):
        self.model_name = model_name
        self.device_pref = device_pref
        self.compute_pref = compute_pref
        self.model = None
        self.device: str | None = None
        self.compute: str | None = None
        self._whisper_cls = None

    def _get_whisper_cls(self):
        if self._whisper_cls is None:
            setup_cuda_dlls()
            from faster_whisper import WhisperModel
            self._whisper_cls = WhisperModel
        return self._whisper_cls

    def _load_model(self, device: str, compute: str) -> None:
        whisper_cls = self._get_whisper_cls()
        model = whisper_cls(self.model_name, device=device, compute_type=compute)
        self.model = model
        self.device = device
        self.compute = compute

    def load(self) -> None:
        if self.model is not None:
            return
        if self.device_pref in ("auto", "cuda"):
            compute = self.compute_pref or "float16"
            try:
                setup_cuda_dlls()
                import ctranslate2
                import numpy as np
                if ctranslate2.get_cuda_device_count() < 1:
                    raise RuntimeError("No CUDA device visible to CTranslate2.")
                self._load_model("cuda", compute)
                # Force CUDA libraries to load now so any DLL mismatch falls back cleanly.
                list(self.model.transcribe(
                    np.zeros(16000, dtype=np.float32),
                    language="en",
                    vad_filter=False,
                    beam_size=1,
                )[0])
                log.info("Loaded Whisper model %s on cuda/%s", self.model_name, compute)
                return
            except Exception as exc:
                if self.device_pref == "cuda":
                    raise
                log.warning("CUDA unavailable (%s: %s); falling back to CPU int8", type(exc).__name__, exc)
        cpu_compute = self.compute_pref or "int8"
        self._load_model("cpu", cpu_compute)
        log.info("Loaded Whisper model %s on cpu/%s", self.model_name, cpu_compute)

    def fallback_to_cpu(self, err: Exception) -> None:
        log.warning("CUDA failed during transcription (%s: %s); falling back to CPU int8", type(err).__name__, err)
        self._load_model("cpu", "int8")


def transcribe_recording(
    engine: TranscriptionEngine,
    media: Path,
    language: str | None = None,
    stopping: threading.Event | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> dict:
    """Transcribe a recording and atomically write .txt, .srt, and .words.json beside it."""
    if not media.is_file():
        raise FileNotFoundError(f"Recording file not found: {media}")
    if stopping is not None and stopping.is_set():
        raise TranscriptionCancelled("Transcription cancelled before start.")

    def report(fraction: float) -> None:
        if on_progress is not None:
            on_progress(min(1.0, max(0.0, float(fraction))))

    report(0.01)
    outs = outputs_for(media)
    lang = (language or "").strip() or None

    has_audio, container_dur = probe_media(media)
    audio = None
    no_audio = has_audio is False
    if not no_audio:
        try:
            audio = decode_audio_ffmpeg(media, stopping=stopping)
        except NoAudio:
            no_audio = True
    if not no_audio and (audio is None or len(audio) < 1600):
        no_audio = True

    if stopping is not None and stopping.is_set():
        raise TranscriptionCancelled("Transcription cancelled after audio decode.")

    report(0.05)

    if no_audio:
        dur = container_dur if container_dur is not None else (len(audio) / 16000.0 if audio is not None else 0.0)
        data = write_outputs(media, outs, [], {
            "duration": round(dur, 3),
            "duration_after_vad": 0.0,
            "language": None,
            "language_probability": None,
            "no_audio_stream": True,
            "model": engine.model_name if engine else None,
            "device": engine.device if engine else None,
            "compute_type": engine.compute if engine else None,
            "vad_filter": True,
        })
        report(1.0)
        return {
            "txt": str(outs[".txt"]),
            "srt": str(outs[".srt"]),
            "json": str(outs[".words.json"]),
            "data": data,
        }

    engine.load()
    kwargs = {
        "language": lang,
        "vad_filter": True,
        "vad_parameters": {"min_silence_duration_ms": 500},
        "word_timestamps": True,
        "beam_size": 5,
        "condition_on_previous_text": False,
    }

    def run_stream():
        segments_gen, info = engine.model.transcribe(audio, **kwargs)
        total_dur = float(getattr(info, "duration", 0.0) or (len(audio) / 16000.0))
        seg_list: list[dict] = []
        last_reported = 0.05
        for seg in segments_gen:
            if stopping is not None and stopping.is_set():
                raise TranscriptionCancelled("Transcription cancelled during shutdown.")
            if total_dur > 0:
                frac = 0.05 + 0.94 * min(1.0, max(0.0, float(seg.end) / total_dur))
                if frac - last_reported >= 0.005:
                    report(frac)
                    last_reported = frac
            text = seg.text.strip()
            if not text:
                continue
            words = [
                {
                    "start": round(float(w.start), 3),
                    "end": round(float(w.end), 3),
                    "word": w.word,
                    "probability": round(float(w.probability), 4),
                }
                for w in (seg.words or [])
            ]
            seg_list.append({
                "id": len(seg_list) + 1,
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
                "text": text,
                "words": words,
            })
        return seg_list, info

    try:
        seg_list, info = run_stream()
    except TranscriptionCancelled:
        raise
    except Exception as exc:
        if engine.device == "cuda" and engine.device_pref == "auto":
            engine.fallback_to_cpu(exc)
            seg_list, info = run_stream()
        else:
            raise

    meta = {
        "duration": round(float(getattr(info, "duration", 0.0) or 0.0), 3),
        "duration_after_vad": round(float(getattr(info, "duration_after_vad", 0.0) or 0.0), 3),
        "language": getattr(info, "language", None),
        "language_probability": round(float(getattr(info, "language_probability", 0.0) or 0.0), 4),
        "model": engine.model_name,
        "device": engine.device,
        "compute_type": engine.compute,
        "vad_filter": True,
    }
    data = write_outputs(media, outs, seg_list, meta)
    report(1.0)
    return {
        "txt": str(outs[".txt"]),
        "srt": str(outs[".srt"]),
        "json": str(outs[".words.json"]),
        "data": data,
    }


def transcription_summary(data: dict) -> dict:
    """Summarize transcript metadata without including any transcript text."""
    duration = data.get("duration")
    return {
        "status": "completed",
        "language": data.get("language") or None,
        "model": data.get("model") or None,
        "duration_seconds": float(duration) if isinstance(duration, (int, float)) else None,
        "word_count": int(data.get("word_count") or 0),
        "has_speech": bool(data.get("speech_detected")),
    }


def safe_transcription_error(exc: Exception) -> str:
    if isinstance(exc, FileNotFoundError):
        return "Recording file could not be found for transcription."
    message = str(exc).strip()
    if message:
        return f"Transcription failed: {message[:240]}"
    return f"Transcription failed ({type(exc).__name__})."


class TranscriptionService(threading.Thread):
    """Dedicated background worker thread for local GPU/CPU transcription."""

    def __init__(self, emit: Callable[[str, dict], None], engine_factory=TranscriptionEngine):
        super().__init__(name="transcription", daemon=True)
        self.emit = emit
        self.engine_factory = engine_factory
        self.commands: queue.Queue[TranscriptionJob] = queue.Queue()
        self.stopping = threading.Event()
        self._engine: TranscriptionEngine | None = None

    def submit(self, job: TranscriptionJob) -> None:
        self.commands.put(job)

    def _get_engine(self, model_name: str) -> TranscriptionEngine:
        if self._engine is None or self._engine.model_name != model_name:
            self._engine = self.engine_factory(model_name=model_name)
        return self._engine

    def run(self) -> None:
        while not self.stopping.is_set():
            try:
                job = self.commands.get(timeout=0.25)
            except queue.Empty:
                continue
            self.emit("started", {"recording_id": job.recording_id, "version": job.version})
            try:
                engine = self._get_engine(job.model_name)
                result = transcribe_recording(
                    engine,
                    Path(job.path),
                    language=job.language or None,
                    stopping=self.stopping,
                    on_progress=lambda progress: self.emit(
                        "progress",
                        {"recording_id": job.recording_id, "version": job.version, "progress": progress},
                    ),
                )
                self.emit(
                    "completed",
                    {
                        "recording_id": job.recording_id,
                        "version": job.version,
                        "txt": result["txt"],
                        "srt": result["srt"],
                        "json": result["json"],
                        "summary": transcription_summary(result.get("data") or {}),
                    },
                )
            except TranscriptionCancelled:
                self.emit("cancelled", {"recording_id": job.recording_id, "version": job.version})
            except Exception as exc:
                log.exception("Transcription failed for recording %s", job.recording_id)
                self.emit(
                    "failed",
                    {
                        "recording_id": job.recording_id,
                        "version": job.version,
                        "error": safe_transcription_error(exc),
                    },
                )
