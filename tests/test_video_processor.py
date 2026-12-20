"""Pruebas unitarias de `publisher/video_processor.py`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from publisher.video_processor import VideoProcessor, sanitize_filename
from shared.models import MetaGrowthError


def test_sanitize_filename_removes_accents_and_special_chars() -> None:
    assert sanitize_filename("Café & Repostería (Edición 2026)!.MP4") == "cafe_reposteria_edicion_2026.mp4"
    assert sanitize_filename("   ---   ") == "video.mp4"
    assert sanitize_filename("promo_reel_01.mov") == "promo_reel_01.mov"


def test_ffmpeg_and_ffprobe_commands_have_required_flags(tmp_path: Path) -> None:
    processor = VideoProcessor(ffmpeg_path="/usr/bin/ffmpeg", ffprobe_path="/usr/bin/ffprobe")
    src = tmp_path / "input.mp4"
    out = tmp_path / "output.mp4"

    ffprobe_cmd = processor.build_ffprobe_command(src)
    assert ffprobe_cmd[0] == "/usr/bin/ffprobe"
    assert "-show_streams" in ffprobe_cmd
    assert "-show_format" in ffprobe_cmd

    ffmpeg_cmd = processor.build_ffmpeg_command(src, out)
    joined = " ".join(ffmpeg_cmd)
    assert "1080:1920" in joined
    assert "-c:v libx264" in joined
    assert "-c:a aac" in joined
    assert "-movflags +faststart" in joined
    assert "-avoid_negative_ts make_non_negative" in joined


def test_process_encode_and_skip_encode_mocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "Mi Video Promoción!.mp4"
    src.write_bytes(b"fake-mp4-bytes-for-test")
    out_dir = tmp_path / "out"

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        exe = Path(cmd[0]).name
        if exe == "ffmpeg":
            output_file = Path(cmd[-1])
            output_file.parent.mkdir(parents=True, exist_ok=True)
            output_file.write_bytes(b"encoded-9x16-mp4-bytes")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if exe == "ffprobe":
            probe_json = {
                "streams": [
                    {"codec_type": "video", "codec_name": "h264", "width": 1080, "height": 1920},
                    {"codec_type": "audio", "codec_name": "aac"},
                ],
                "format": {"duration": "15.4", "size": "24"},
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(probe_json), stderr="")
        raise AssertionError(f"Comando inesperado: {cmd}")

    monkeypatch.setattr("publisher.video_processor.subprocess.run", fake_run)

    processor = VideoProcessor(output_dir=out_dir)
    encoded_meta = processor.process(src, skip_encode=False)
    assert encoded_meta.encoded is True
    assert encoded_meta.sanitized_filename == "mi_video_promocion_reel_9x16.mp4"
    assert encoded_meta.width == 1080
    assert encoded_meta.height == 1920
    assert encoded_meta.duration_sec == 15.4
    assert encoded_meta.video_codec == "h264"
    assert encoded_meta.audio_codec == "aac"

    skipped_meta = processor.process(src, skip_encode=True)
    assert skipped_meta.encoded is False
    assert skipped_meta.sanitized_filename == "mi_video_promocion.mp4"
    assert skipped_meta.processed_path.is_file()


def test_process_missing_file_raises(tmp_path: Path) -> None:
    processor = VideoProcessor()
    with pytest.raises(FileNotFoundError):
        processor.process(tmp_path / "no_existe.mp4")


def test_probe_rejects_video_without_video_stream(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audio_only = tmp_path / "only_audio.mp4"
    audio_only.write_bytes(b"audio")

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"streams": [{"codec_type": "audio"}], "format": {"duration": "5.0"}}),
            stderr="",
        )

    monkeypatch.setattr("publisher.video_processor.subprocess.run", fake_run)
    processor = VideoProcessor()
    with pytest.raises(MetaGrowthError):
        processor.probe(audio_only)
