"""Offline tests for the GPU transcription pipeline, delay scheduling, and invalidation."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from vmix_youtube_uploader.config import Settings, load_settings, save_settings
from vmix_youtube_uploader.database import Database
from vmix_youtube_uploader.models import Snapshot, Status
from vmix_youtube_uploader.transcription import (
    NoAudio,
    TranscriptionCancelled,
    TranscriptionEngine,
    TranscriptionJob,
    TranscriptionService,
    setup_cuda_dlls,
    srt_time,
    transcribe_recording,
)


@dataclass
class FakeWord:
    start: float
    end: float
    word: str
    probability: float


@dataclass
class FakeSegment:
    start: float
    end: float
    text: str
    words: list[FakeWord]


class FakeWhisperModel:
    def __init__(self, segments, duration=10.0, language="en", fail_on_stream=False):
        self.segments = segments
        self.duration = duration
        self.language = language
        self.fail_on_stream = fail_on_stream
        self.calls = []

    def transcribe(self, audio, **kwargs):
        self.calls.append(kwargs)
        info = SimpleNamespace(
            duration=self.duration,
            duration_after_vad=self.duration * 0.8,
            language=self.language,
            language_probability=0.9876,
        )
        def gen():
            if self.fail_on_stream:
                raise RuntimeError("CUDA out of memory")
            for seg in self.segments:
                yield seg
        return gen(), info


class FakeEngine(TranscriptionEngine):
    def __init__(self, model, device="cuda", compute="float16", fallback_model=None):
        super().__init__(model_name="large-v3-turbo", device_pref="auto")
        self.model = model
        self.device = device
        self.compute = compute
        self.fallback_model = fallback_model
        self.fell_back = False

    def load(self) -> None:
        return

    def fallback_to_cpu(self, err: Exception) -> None:
        self.fell_back = True
        self.device = "cpu"
        self.compute = "int8"
        if self.fallback_model is not None:
            self.model = self.fallback_model


def test_srt_time_formatting():
    assert srt_time(-1.0) == "00:00:00,000"
    assert srt_time(0.0) == "00:00:00,000"
    assert srt_time(65.432) == "00:01:05,432"
    assert srt_time(3661.5) == "01:01:01,500"


def test_transcribe_recording_streams_progress_and_writes_exact_sidecars(tmp_path, monkeypatch):
    media = tmp_path / "ACLA Talk.mp4"
    media.write_bytes(b"fake-video-bytes")
    original_bytes = media.read_bytes()

    monkeypatch.setattr("vmix_youtube_uploader.transcription.probe_media", lambda p: (True, 10.0))
    monkeypatch.setattr(
        "vmix_youtube_uploader.transcription.decode_audio_ffmpeg",
        lambda p, stopping=None: np.zeros(160000, dtype=np.float32),
    )

    segments = [
        FakeSegment(0.5, 4.0, " Welcome to the Adventurers' Club. ", [
            FakeWord(0.5, 1.0, " Welcome", 0.99),
            FakeWord(1.0, 2.0, " to", 0.98),
        ]),
        FakeSegment(5.0, 9.5, "Tonight's talk begins now.", [
            FakeWord(5.0, 6.0, " Tonight's", 0.97),
            FakeWord(6.0, 9.5, " talk", 0.96),
        ]),
    ]
    model = FakeWhisperModel(segments, duration=10.0)
    engine = FakeEngine(model)
    progress_values: list[float] = []

    result = transcribe_recording(engine, media, language="en", on_progress=progress_values.append)

    # Source file is never modified.
    assert media.read_bytes() == original_bytes
    # Progress starts near 0, advances through decode (0.05) and segments, and ends at 1.0.
    assert progress_values[0] == pytest.approx(0.01)
    assert 0.05 in progress_values
    assert any(0.3 < p < 0.95 for p in progress_values)
    assert progress_values[-1] == pytest.approx(1.0)
    assert progress_values == sorted(progress_values)

    # Verify Whisper call flags match Video Editor's pipeline.
    assert len(model.calls) == 1
    call = model.calls[0]
    assert call["vad_filter"] is True
    assert call["vad_parameters"] == {"min_silence_duration_ms": 500}
    assert call["word_timestamps"] is True
    assert call["beam_size"] == 5
    assert call["condition_on_previous_text"] is False
    assert call["language"] == "en"

    # Verify .txt, .srt, and .words.json outputs.
    txt_path = tmp_path / "ACLA Talk.txt"
    srt_path = tmp_path / "ACLA Talk.srt"
    json_path = tmp_path / "ACLA Talk.words.json"
    assert result["txt"] == str(txt_path)
    assert result["srt"] == str(srt_path)
    assert result["json"] == str(json_path)

    assert txt_path.read_text(encoding="utf-8") == (
        "Welcome to the Adventurers' Club.\nTonight's talk begins now.\n"
    )
    srt_text = srt_path.read_text(encoding="utf-8")
    assert "00:00:00,500 --> 00:00:04,000" in srt_text
    assert "00:00:05,000 --> 00:00:09,500" in srt_text

    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["source"] == str(media)
    assert data["source_size_bytes"] == len(original_bytes)
    assert data["speech_detected"] is True
    assert data["segment_count"] == 2
    assert data["word_count"] == 4
    assert data["model"] == "large-v3-turbo"
    assert data["device"] == "cuda"
    assert data["compute_type"] == "float16"
    assert data["language"] == "en"
    assert len(data["segments"]) == 2
    assert data["segments"][0]["words"][0]["word"] == " Welcome"


def test_transcribe_recording_handles_no_audio_and_no_speech(tmp_path, monkeypatch):
    media = tmp_path / "silent.mp4"
    media.write_bytes(b"video")

    monkeypatch.setattr("vmix_youtube_uploader.transcription.probe_media", lambda p: (False, 12.5))
    engine = FakeEngine(FakeWhisperModel([]))
    transcribe_recording(engine, media)
    assert (tmp_path / "silent.txt").read_text(encoding="utf-8") == "[No audio track]\n"
    assert (tmp_path / "silent.srt").read_text(encoding="utf-8") == ""
    data = json.loads((tmp_path / "silent.words.json").read_text(encoding="utf-8"))
    assert data["no_audio_stream"] is True
    assert data["speech_detected"] is False

    # Now with audio stream but no speech segments.
    monkeypatch.setattr("vmix_youtube_uploader.transcription.probe_media", lambda p: (True, 5.0))
    monkeypatch.setattr(
        "vmix_youtube_uploader.transcription.decode_audio_ffmpeg",
        lambda p, stopping=None: np.zeros(80000, dtype=np.float32),
    )
    transcribe_recording(engine, media)
    assert (tmp_path / "silent.txt").read_text(encoding="utf-8") == "[No speech detected]\n"


def test_transcribe_recording_falls_back_to_cpu_on_cuda_runtime_error(tmp_path, monkeypatch):
    media = tmp_path / "talk.mp4"
    media.write_bytes(b"video")
    monkeypatch.setattr("vmix_youtube_uploader.transcription.probe_media", lambda p: (True, 4.0))
    monkeypatch.setattr(
        "vmix_youtube_uploader.transcription.decode_audio_ffmpeg",
        lambda p, stopping=None: np.zeros(64000, dtype=np.float32),
    )
    bad_cuda = FakeWhisperModel([], fail_on_stream=True)
    good_cpu = FakeWhisperModel([FakeSegment(0.0, 2.0, "Fallback worked", [])], duration=4.0)
    engine = FakeEngine(bad_cuda, device="cuda", compute="float16", fallback_model=good_cpu)

    transcribe_recording(engine, media)
    assert engine.fell_back is True
    assert engine.device == "cpu"
    assert engine.compute == "int8"
    assert "Fallback worked" in (tmp_path / "talk.txt").read_text(encoding="utf-8")


def test_transcribe_recording_cancels_when_stopping(tmp_path, monkeypatch):
    media = tmp_path / "cancel.mp4"
    media.write_bytes(b"video")
    stopping = threading.Event()
    monkeypatch.setattr("vmix_youtube_uploader.transcription.probe_media", lambda p: (True, 10.0))
    monkeypatch.setattr(
        "vmix_youtube_uploader.transcription.decode_audio_ffmpeg",
        lambda p, stopping=None: np.zeros(160000, dtype=np.float32),
    )

    def segment_gen():
        yield FakeSegment(0.0, 2.0, "First", [])
        stopping.set()
        yield FakeSegment(2.0, 4.0, "Second", [])

    class CancellingModel:
        def transcribe(self, audio, **kwargs):
            return segment_gen(), SimpleNamespace(duration=10.0, duration_after_vad=10.0, language="en", language_probability=0.9)

    with pytest.raises(TranscriptionCancelled):
        transcribe_recording(FakeEngine(CancellingModel()), media, stopping=stopping)


def test_setup_cuda_dlls_discovers_frozen_and_venv_dirs(tmp_path, monkeypatch):
    fake_nvidia = tmp_path / "Lib" / "site-packages" / "nvidia" / "cublas" / "bin"
    fake_nvidia.mkdir(parents=True)
    monkeypatch.setattr("vmix_youtube_uploader.transcription.os.name", "nt")
    monkeypatch.setattr("vmix_youtube_uploader.transcription.sys.prefix", str(tmp_path))
    monkeypatch.setattr("vmix_youtube_uploader.transcription.sys.frozen", False, raising=False)
    added_dirs = []
    monkeypatch.setattr("vmix_youtube_uploader.transcription.os.add_dll_directory", lambda d: added_dirs.append(d), raising=False)

    found = setup_cuda_dlls()
    assert str(fake_nvidia) in found
    assert str(fake_nvidia) in added_dirs


def test_database_delay_scheduling_recovery_and_file_change_invalidation(tmp_path):
    db = Database(tmp_path / "queue.sqlite3")
    try:
        video = tmp_path / "talk.mp4"
        video.write_bytes(b"version-1")
        rec = db.observe(Snapshot.read(video), "desc")
        db.ready(rec.id, "fp1")

        # Schedule 5 minutes in the future.
        now_dt = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
        due_dt = now_dt + timedelta(minutes=5)
        db.schedule_transcription(rec.id, due_dt.isoformat())

        assert db.due_transcriptions((now_dt + timedelta(minutes=4)).isoformat()) == []
        due = db.due_transcriptions((now_dt + timedelta(minutes=5)).isoformat())
        assert [r.id for r in due] == [rec.id]

        # Start and report progress.
        version = (rec.identity, rec.size, rec.mtime_ns)
        db.transcription_event("started", {"recording_id": rec.id, "version": version})
        db.transcription_event("progress", {"recording_id": rec.id, "version": version, "progress": 0.42})
        mid = db.get(rec.id)
        assert mid.transcription_status == "transcribing"
        assert mid.transcription_progress == pytest.approx(0.42)

        # Startup recovery resets interrupted 'transcribing' to 'pending'.
        db.recover(uploads=False)
        recovered = db.get(rec.id)
        assert recovered.transcription_status == "pending"
        assert recovered.transcription_progress == 0.0

        # Complete transcription.
        db.transcription_event("completed", {
            "recording_id": rec.id, "version": version,
            "txt": str(tmp_path / "talk.txt"),
            "srt": str(tmp_path / "talk.srt"),
            "json": str(tmp_path / "talk.words.json"),
        })
        done = db.get(rec.id)
        assert done.transcription_status == "completed"
        assert done.transcript_txt == str(tmp_path / "talk.txt")

        # Altering source file invalidates stale transcription and Drive state.
        video.write_bytes(b"version-2-much-longer")
        changed = db.observe(Snapshot.read(video), "desc")
        assert changed.transcription_status == "none"
        assert changed.transcript_txt is None
        assert changed.drive_status == "none"

        # Stale completion event for old version is ignored.
        db.transcription_event("completed", {
            "recording_id": rec.id, "version": version,
            "txt": "stale.txt", "srt": "stale.srt", "json": "stale.json",
        })
        assert db.get(rec.id).transcription_status == "none"
    finally:
        db.close()


def test_transcription_service_emits_lifecycle_events(tmp_path, monkeypatch):
    video = tmp_path / "svc.mp4"
    video.write_bytes(b"video")
    monkeypatch.setattr("vmix_youtube_uploader.transcription.probe_media", lambda p: (True, 2.0))
    monkeypatch.setattr(
        "vmix_youtube_uploader.transcription.decode_audio_ffmpeg",
        lambda p, stopping=None: np.zeros(32000, dtype=np.float32),
    )

    events = []
    done_ev = threading.Event()
    def emit(kind, data):
        events.append((kind, data))
        if kind in {"completed", "failed", "cancelled"}:
            done_ev.set()

    fake_model = FakeWhisperModel([FakeSegment(0.0, 2.0, "Hello world", [])], duration=2.0)
    svc = TranscriptionService(emit, engine_factory=lambda model_name: FakeEngine(fake_model))
    svc.start()
    try:
        svc.submit(TranscriptionJob(1, str(video), ("id", 5, 100), "large-v3-turbo", "en"))
        assert done_ev.wait(timeout=10)
    finally:
        svc.stopping.set()
        svc.join(timeout=5)

    kinds = [k for k, _ in events]
    assert kinds[0] == "started"
    assert "progress" in kinds
    assert kinds[-1] == "completed"
    summary = events[-1][1]["summary"]
    assert summary["status"] == "completed" and summary["has_speech"] is True
    assert summary["duration_seconds"] == 2.0
    assert "Hello world" not in repr(summary)


def test_transcription_settings_round_trip_and_validation(tmp_path):
    settings = Settings(
        transcription_enabled=True,
        transcription_delay_minutes=10,
        transcription_model="large-v3-turbo",
        transcription_language="en",
        drive_folder_id="folder123",
        drive_folder_name="Talk Transcripts",
    )
    path = tmp_path / "settings.json"
    save_settings(path, settings)
    assert load_settings(path) == settings

    with pytest.raises(ValueError, match="delay"):
        Settings(transcription_delay_minutes=-1).validate()
    with pytest.raises(ValueError, match="model"):
        Settings(transcription_model="   ").validate()
