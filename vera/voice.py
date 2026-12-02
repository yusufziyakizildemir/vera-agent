"""VERA Ücretsiz Türkçe Ses Motoru (Groq Whisper STT + Edge-TTS -> FFmpeg OGG Opus)."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path

import edge_tts
import httpx

from vera.config import Settings
from vera.llm import LLMRouter

logger = logging.getLogger("vera.voice")


def clean_text_for_speech(text: str, max_chars: int = 1200) -> str:
    """Strips Markdown symbols, emojis, code blocks, and URLs for fluent Turkish voice output."""
    text = re.sub(r"```[\s\S]*?```", " kod bloğu. ", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^\)]+\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]", r"\1: ", text)
    text = re.sub(r"https?://\S+", "", text)
    # Convert Turkish percentage format %84.0 -> yüzde 84
    text = re.sub(r"%\s*(\d+)(?:[.,]\d+)?", r"yüzde \1", text)
    # Remove emojis and pictographs so TTS never spells out emoji names
    text = re.sub(r"[\U00010000-\U0010ffff\u2600-\u27bf\ufe0f]+", " ", text)
    text = re.sub(r"[-─═]{2,}", ". ", text)
    text = re.sub(r"(?m)^\s*[•*\-+]\s+", "", text)
    text = re.sub(r"[#*_~>|]+", " ", text)
    text = re.sub(r"\n+", ". ", text)
    text = re.sub(r"(\.\s*){2,}", ". ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_chars:
        text = text[:max_chars].rsplit(" ", 1)[0] + "... Detaylar ekranda mevcut Efendim."
    return text


class VoiceEngine:
    """Handles Speech-to-Text (Groq Whisper + Gemini fallback) and Text-to-Speech (Edge-TTS)."""

    def __init__(self, settings: Settings, llm: LLMRouter):
        self.settings = settings
        self.llm = llm
        self.last_engine = "edge"
        self._clone_client = None
        self._clone_lock = threading.Lock()
        self._clone_cooldown_until: float = 0.0

    def _get_clone_client(self):
        with self._clone_lock:
            if self._clone_client is None:
                from gradio_client import Client

                s = self.settings
                self._clone_client = Client(
                    s.voice_clone_space, token=s.hf_token or None, verbose=False
                )
            return self._clone_client

    async def warmup(self) -> None:
        """Pre-initializes the remote XTTS Gradio client cleanly in the background."""
        s = self.settings
        if not (s.voice_clone_enabled and s.voice_reference_path.exists()):
            return
        try:
            await asyncio.to_thread(self._get_clone_client)
        except Exception:
            pass

    async def transcribe(
        self, audio_bytes: bytes, filename: str = "voice.ogg", mime_type: str = "audio/ogg"
    ) -> str:
        """Transcribes incoming Turkish voice notes via Groq Whisper (free) with Gemini fallback."""
        if self.settings.groq_api_key:
            try:
                async with httpx.AsyncClient(timeout=35.0) as client:
                    resp = await client.post(
                        "https://api.groq.com/openai/v1/audio/transcriptions",
                        headers={"Authorization": f"Bearer {self.settings.groq_api_key}"},
                        files={"file": (filename, audio_bytes, mime_type)},
                        data={
                            "model": "whisper-large-v3-turbo",
                            "language": self.settings.language or "tr",
                            "response_format": "json",
                        },
                    )
                    resp.raise_for_status()
                    text = (resp.json().get("text") or "").strip()
                    if text:
                        return text
            except Exception as exc:
                logger.warning("Groq Whisper hata verdi, Gemini STT yedeğine geçiliyor: %s", exc)

        # Fallback to Gemini native audio understanding
        return await self.llm.transcribe_with_gemini(audio_bytes=audio_bytes, mime_type=mime_type)

    async def synthesize_cloned(self, speech_text: str) -> bytes | None:
        """Speaks with the user's reference voice via free XTTS v2 Space (None on any failure)."""
        s = self.settings
        if not (s.voice_clone_enabled and s.voice_reference_path.exists()):
            return None
        if time.monotonic() < self._clone_cooldown_until:
            return None
        base = (s.public_base_url or "").rstrip("/")
        if not base.startswith("https://"):
            return None
        if len(speech_text) > s.voice_clone_max_chars:
            return None
        ref_url = f"{base}/api/voice/ref/{s.voice_ref_token}.wav"

        def _call() -> bytes | None:
            client = self._get_clone_client()
            out = client.predict(
                text=speech_text,
                reference_audio_url=ref_url,
                example_audio_name=None,
                language="Turkish",
                temperature=0.65,
                speed=1.12,
                gpt_cond_len=8,
                remove_silence_enabled=False,
                text_splitting_method="No splitting",
                enable_preprocessing=False,
                api_name="/voice_clone_synthesis",
            )
            path = out[0] if isinstance(out, (list, tuple)) else out
            return Path(str(path)).read_bytes()

        try:
            wav = await asyncio.wait_for(asyncio.to_thread(_call), timeout=s.voice_clone_timeout)
        except Exception as exc:
            with self._clone_lock:
                self._clone_client = None
                self._clone_cooldown_until = time.monotonic() + 180.0
            logger.warning("Ses klonlama atlandı (3dk bekleme), Edge-TTS yedeği: %s", exc)
            return None
        if not wav:
            return None
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return wav
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-y", "-i", "pipe:0", "-f", "mp3", "-b:a", "64k", "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        mp3, _ = await proc.communicate(wav)
        return mp3 if proc.returncode == 0 and mp3 else wav

    async def synthesize_local_turbo(self, speech_text: str) -> bytes | None:
        """Calls the user's home RTX 2070 Turbo TTS node (3s timeout, no char limit)."""
        url = (self.settings.local_tts_url or "").strip().rstrip("/")
        if not url:
            return None
        headers: dict[str, str] = {}
        secret = (self.settings.local_tts_secret or "").strip()
        if secret:
            headers["Authorization"] = f"Bearer {secret}"
        try:
            async with httpx.AsyncClient(timeout=3.0, follow_redirects=True) as client:
                resp = await client.post(
                    f"{url}/synthesize",
                    headers=headers,
                    json={"text": speech_text, "language": "tr"},
                )
                if resp.status_code == 200 and resp.content:
                    return resp.content
        except Exception as exc:
            logger.debug("Yerel RTX 2070 Turbo TTS ulaşılamadı, bulut yedeğine düşülüyor: %s", exc)
        return None

    async def synthesize_mp3(self, text: str, voice: str | None = None) -> bytes:
        """Local RTX 2070 Turbo first -> HF XTTS v2 clone -> Edge-TTS fallback."""
        speech_text = clean_text_for_speech(text)
        if not speech_text:
            raise ValueError("Seslendirilecek metin boş.")

        local_audio = await self.synthesize_local_turbo(speech_text)
        if local_audio:
            self.last_engine = "local_turbo"
            return local_audio

        self.last_engine = "edge"
        cloned = await self.synthesize_cloned(speech_text)
        if cloned:
            self.last_engine = "clone"
            return cloned

        selected_voice = (voice or self.settings.tts_voice or "tr-TR-AhmetNeural").strip()
        communicate = edge_tts.Communicate(speech_text, voice=selected_voice, rate="+18%")
        audio_chunks: list[bytes] = []
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                audio_chunks.append(chunk["data"])
        if not audio_chunks:
            raise RuntimeError("TTS ses verisi üretilemedi.")
        return b"".join(audio_chunks)

    async def synthesize_telegram_ogg(self, text: str) -> bytes:
        """Synthesizes Turkish speech and encodes to OGG/Opus for native Telegram voice bubbles."""
        mp3_bytes = await self.synthesize_mp3(text)
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            logger.warning("ffmpeg bulunamadı, ham MP3 döndürülüyor.")
            return mp3_bytes

        with tempfile.TemporaryDirectory() as tmpdir:
            mp3_path = Path(tmpdir) / "in.mp3"
            ogg_path = Path(tmpdir) / "out.ogg"
            mp3_path.write_bytes(mp3_bytes)

            proc = await asyncio.create_subprocess_exec(
                ffmpeg,
                "-y",
                "-i",
                str(mp3_path),
                "-c:a",
                "libopus",
                "-b:a",
                "48k",
                "-ar",
                "48000",
                "-ac",
                "1",
                str(ogg_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0 or not ogg_path.exists():
                logger.warning("ffmpeg ogg dönüşümü başarısız: %s", stderr.decode(errors="ignore")[:300])
                return mp3_bytes
            return ogg_path.read_bytes()
