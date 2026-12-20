"""Procesamiento, inspección y normalización vertical 9:16 con FFmpeg/FFprobe."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from shared.models import MetaGrowthError


def sanitize_filename(filename: str) -> str:
    """Convierte un nombre de archivo a ASCII limpio seguro para Meta API y Linux."""
    raw_path = Path(filename)
    raw_stem = raw_path.stem
    raw_suffix = raw_path.suffix

    norm_stem = unicodedata.normalize("NFKD", raw_stem).encode("ascii", "ignore").decode("ascii")
    clean_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", norm_stem).strip("_-").lower()
    clean_stem = re.sub(r"_+", "_", clean_stem) or "video"

    norm_suffix = unicodedata.normalize("NFKD", raw_suffix).encode("ascii", "ignore").decode("ascii")
    clean_suffix = re.sub(r"[^A-Za-z0-9.]+", "", norm_suffix).lower()
    if not clean_suffix or not clean_suffix.startswith(".") or clean_suffix == ".":
        clean_suffix = ".mp4"

    return f"{clean_stem}{clean_suffix}"


def compute_file_sha256(path: Path) -> str:
    """Calcula el hash SHA-256 en bloques de 64 KiB."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def extract_thumbnail_frame(
    video_path: Path,
    output_image: Path,
    *,
    ffmpeg_path: str = "ffmpeg",
) -> Path:
    """Extrae un fotograma JPG desde el video para usarlo como miniatura en `/adimages`."""
    if not video_path.is_file():
        raise FileNotFoundError(f"Video no encontrado para extraer miniatura: {video_path}")
    output_image.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_path,
        "-y",
        "-ss",
        "00:00:00.5",
        "-i",
        str(video_path),
        "-vframes",
        "1",
        "-q:v",
        "2",
        str(output_image),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    except OSError as exc:
        raise MetaGrowthError(f"No se pudo ejecutar ffmpeg '{ffmpeg_path}': {exc}") from exc
    if proc.returncode != 0 or not output_image.is_file():
        stderr = (proc.stderr or "").strip()
        raise MetaGrowthError(f"No se pudo extraer miniatura de '{video_path.name}': {stderr}")
    return output_image


class VideoMetadata(BaseModel):
    """Metadatos validados de un video listo para Reels / Meta Ads."""

    model_config = ConfigDict(extra="forbid")

    source_path: Path
    processed_path: Path
    sanitized_filename: str = Field(..., min_length=1)
    file_sha256: str = Field(..., min_length=64, max_length=64)
    duration_sec: float = Field(..., gt=0)
    width: int = Field(..., gt=0)
    height: int = Field(..., gt=0)
    size_bytes: int = Field(..., gt=0)
    video_codec: str | None = None
    audio_codec: str | None = None
    encoded: bool = True


class VideoProcessor:
    """Inspecciona con ffprobe y normaliza videos a 9:16 (1080x1920) con FFmpeg."""

    def __init__(
        self,
        ffmpeg_path: str = "ffmpeg",
        ffprobe_path: str = "ffprobe",
        output_dir: Path | None = None,
    ) -> None:
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self.output_dir = output_dir

    def build_ffprobe_command(self, video_path: Path) -> list[str]:
        return [
            self.ffprobe_path,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(video_path),
        ]

    def build_ffmpeg_command(self, source_path: Path, output_path: Path) -> list[str]:
        return [
            self.ffmpeg_path,
            "-y",
            "-i",
            str(source_path),
            "-vf",
            "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ar",
            "44100",
            "-movflags",
            "+faststart",
            "-avoid_negative_ts",
            "make_non_negative",
            str(output_path),
        ]

    def probe(self, video_path: Path) -> dict[str, Any]:
        """Extrae duración, resolución, códecs y tamaño usando `ffprobe`."""
        if not video_path.is_file():
            raise FileNotFoundError(f"Video no encontrado para inspección: {video_path}")

        cmd = self.build_ffprobe_command(video_path)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except OSError as exc:
            raise MetaGrowthError(f"No se pudo ejecutar ffprobe '{self.ffprobe_path}': {exc}") from exc

        if proc.returncode != 0:
            stderr = (proc.stderr or "").strip()
            raise MetaGrowthError(f"ffprobe falló (código {proc.returncode}): {stderr}")

        try:
            payload = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise MetaGrowthError("ffprobe devolvió una salida JSON inválida.") from exc

        streams = payload.get("streams", [])
        fmt = payload.get("format", {})

        video_stream = next(
            (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"),
            None,
        )
        if video_stream is None:
            raise MetaGrowthError(f"El archivo '{video_path.name}' no contiene stream de video válido.")

        audio_stream = next(
            (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"),
            None,
        )

        raw_duration = fmt.get("duration") or video_stream.get("duration") or 0
        duration_sec = float(raw_duration)
        width = int(video_stream.get("width") or 0)
        height = int(video_stream.get("height") or 0)
        size_bytes = int(fmt.get("size") or video_path.stat().st_size)

        if duration_sec <= 0 or width <= 0 or height <= 0:
            raise MetaGrowthError(
                f"Metadatos de video inválidos en '{video_path.name}': "
                f"duration={duration_sec}, width={width}, height={height}."
            )

        return {
            "duration_sec": round(duration_sec, 3),
            "width": width,
            "height": height,
            "size_bytes": size_bytes,
            "video_codec": video_stream.get("codec_name"),
            "audio_codec": audio_stream.get("codec_name") if audio_stream else None,
        }

    def process(
        self,
        source_path: Path | str,
        *,
        skip_encode: bool = False,
        output_dir: Path | None = None,
    ) -> VideoMetadata:
        """Normaliza el video a 9:16 listo para Reels o valida sin recodificar (`skip_encode`)."""
        src = Path(source_path).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Archivo de video no encontrado: {src}")

        sanitized = sanitize_filename(src.name)
        target_dir = (output_dir or self.output_dir or (src.parent / "processed")).resolve()
        target_dir.mkdir(parents=True, exist_ok=True)

        if skip_encode:
            if src.name != sanitized:
                processed = target_dir / sanitized
                shutil.copy2(src, processed)
            else:
                processed = src
            encoded = False
        else:
            stem = Path(sanitized).stem
            processed = target_dir / f"{stem}_reel_9x16.mp4"
            cmd = self.build_ffmpeg_command(src, processed)
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=False,
                )
            except OSError as exc:
                raise MetaGrowthError(f"No se pudo ejecutar ffmpeg '{self.ffmpeg_path}': {exc}") from exc

            if proc.returncode != 0 or not processed.is_file():
                stderr = (proc.stderr or "").strip()
                raise MetaGrowthError(f"ffmpeg falló al procesar '{src.name}': {stderr}")
            encoded = True

        info = self.probe(processed)
        sha256 = compute_file_sha256(processed)

        return VideoMetadata(
            source_path=src,
            processed_path=processed,
            sanitized_filename=processed.name,
            file_sha256=sha256,
            duration_sec=info["duration_sec"],
            width=info["width"],
            height=info["height"],
            size_bytes=info["size_bytes"],
            video_codec=info["video_codec"],
            audio_codec=info["audio_codec"],
            encoded=encoded,
        )
