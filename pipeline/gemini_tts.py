"""Gemini text-to-speech: the one TTS path for Lotus Lane audio.

Replaces OpenAI tts-1-hd (shut off 6 Jan 2027). Used by the podcast
(generate_podcast.py) and the hook reels (hook_reel_generator.py).

The API returns WAV (24 kHz, mono, 16-bit PCM). Long scripts are split at
sentence boundaries, each chunk is synthesized separately, the PCM is joined,
and the result is encoded to MP3 once with ffmpeg so there is no seam between
chunks and only one lossy encode.

The model reads the text verbatim, so delivery instructions go in the
`speech_metadata` style annotation, never in the text itself.

TWO BACKENDS (2026-12-13). `aistudio` calls the Gemini API with an API key, on
an AI Studio project billed by PREPAID credits; on 11 Dec those ran out and the
podcast failed with a 402. `vertex` calls the same model through Vertex AI on a
GCP project, billed to the monthly postpaid Cloud invoice, authenticated with
the workflow's service account. GEMINI_TTS_BACKEND picks one; unset, a run with
an API key uses aistudio and one without uses vertex.

Vertex does not take the style annotation for this model: its Interactions API
refuses the model, generateContent refuses a systemInstruction, and a style
written into the text is read aloud (measured: 2.8s -> 11.8s for one sentence).
So on vertex the style is dropped and the voice carries the delivery.
"""

from __future__ import annotations

import base64
import io
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path

import httpx

GEMINI_TTS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
VERTEX_TTS_URL = ("https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/"
                  "publishers/google/models/{model}:generateContent")
# The GCP project whose postpaid billing account pays for the vertex backend.
DEFAULT_VERTEX_PROJECT = "astromedha-cron"
GEMINI_TTS_MODEL = "gemini-3.8-flash-tts"
# "Warm" in Google's voice list; chosen to replace OpenAI's nova.
GEMINI_TTS_VOICE = "Sulafat"

# The request limit is 8,192 input tokens; 3,000 characters is far inside it.
TTS_CHUNK_LIMIT = 3000

# Format the API returns when the payload is raw PCM rather than a RIFF file.
DEFAULT_SAMPLE_RATE = 24_000
DEFAULT_CHANNELS = 1
DEFAULT_SAMPLE_WIDTH = 2

# 25 output audio tokens per second of speech (Google's published rate).
AUDIO_TOKENS_PER_SECOND = 25


@dataclass
class TTSResult:
    pcm: bytes
    sample_rate: int = DEFAULT_SAMPLE_RATE
    channels: int = DEFAULT_CHANNELS
    sample_width: int = DEFAULT_SAMPLE_WIDTH
    input_tokens: int | None = None
    output_audio_tokens: int | None = None
    # True when the response carried no usage block and the token counts
    # were derived (audio: 25/s of decoded audio; input: chars/4).
    tokens_estimated: bool = False
    requests: int = 1
    chunk_chars: list[int] = field(default_factory=list)

    @property
    def duration_seconds(self) -> float:
        frame = self.channels * self.sample_width
        return len(self.pcm) / frame / self.sample_rate

    @property
    def cost_usd(self) -> float | None:
        if self.input_tokens is None or self.output_audio_tokens is None:
            return None
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from usage_logger import gemini_tts_cost
        return gemini_tts_cost(self.input_tokens, self.output_audio_tokens)


def api_key() -> str:
    return os.environ.get("GEMINI_API_KEY", "")


def backend(key: str | None = None) -> str:
    """"vertex" or "aistudio". GEMINI_TTS_BACKEND wins; otherwise a key, passed
    or in the environment, means aistudio. See the module docstring."""
    b = os.environ.get("GEMINI_TTS_BACKEND", "").strip().lower()
    if b in ("vertex", "aistudio"):
        return b
    return "aistudio" if (key or api_key()) else "vertex"


def vertex_project() -> str:
    return (os.environ.get("GEMINI_TTS_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT")
            or DEFAULT_VERTEX_PROJECT)


_TOKEN: dict = {}


def _vertex_token() -> str:
    """An OAuth access token from Application Default Credentials (the
    workflow's google-github-actions/auth step, or gcloud ADC locally)."""
    import google.auth
    import google.auth.transport.requests
    creds = _TOKEN.get("creds")
    if creds is None:
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        _TOKEN["creds"] = creds
    if not creds.valid:
        creds.refresh(google.auth.transport.requests.Request())
    return creds.token


def build_vertex_request(text: str, voice: str = GEMINI_TTS_VOICE) -> dict:
    """generateContent body for the vertex backend. No style: see the docstring."""
    return {
        "contents": [{"role": "user", "parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}},
        },
    }


def vertex_to_payload(resp: dict) -> dict:
    """Map a generateContent response onto the Interactions shape that
    parse_audio_response reads, so both backends decode the same way."""
    content = []
    for cand in resp.get("candidates") or []:
        for part in ((cand or {}).get("content") or {}).get("parts") or []:
            inline = (part or {}).get("inlineData") or {}
            if inline.get("data"):
                content.append({"type": "audio", "data": inline["data"],
                                "mime_type": inline.get("mimeType")})
    payload: dict = {"steps": [{"content": content}]}
    um = resp.get("usageMetadata")
    if isinstance(um, dict):
        usage: dict = {}
        if isinstance(um.get("promptTokenCount"), int):
            usage["input_tokens"] = um["promptTokenCount"]
        audio = [d.get("tokenCount") for d in um.get("candidatesTokensDetails") or []
                 if isinstance(d, dict) and str(d.get("modality", "")).upper() == "AUDIO"
                 and isinstance(d.get("tokenCount"), int)]
        if audio:
            usage["output_tokens_by_modality"] = {"audio": sum(audio)}
        payload["usage"] = usage
    return payload


def build_request(text: str, voice: str = GEMINI_TTS_VOICE, style: str | None = None) -> dict:
    """JSON body for one synthesis request."""
    item: dict = {"type": "text", "text": text}
    if style:
        item["annotations"] = [{"type": "speech_metadata", "style": style}]
    return {
        "model": GEMINI_TTS_MODEL,
        "input": [{"type": "user_input", "content": [item]}],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": voice}]},
    }


def _find_audio_item(payload: dict) -> dict | None:
    steps = payload.get("steps")
    if not isinstance(steps, list):
        return None
    for step in steps:
        if not isinstance(step, dict):
            continue
        contents = step.get("content")
        if isinstance(contents, dict):
            contents = [contents]
        if not isinstance(contents, list):
            continue
        for c in contents:
            if isinstance(c, dict) and c.get("type") == "audio" and c.get("data"):
                return c
    return None


def _usage_tokens(payload: dict) -> tuple[int | None, int | None]:
    """(input_tokens, output_audio_tokens) from the response's usage block.
    None for a count the response did not carry."""
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None, None
    input_tokens = None
    for key in ("total_input_tokens", "input_tokens", "prompt_tokens"):
        if isinstance(usage.get(key), int):
            input_tokens = usage[key]
            break
    audio_tokens = None
    by_mod = usage.get("output_tokens_by_modality")
    if isinstance(by_mod, dict):
        for k, v in by_mod.items():
            if str(k).lower() == "audio" and isinstance(v, int):
                audio_tokens = v
    elif isinstance(by_mod, list):
        for m in by_mod:
            if isinstance(m, dict) and str(m.get("modality", "")).lower() == "audio":
                for k in ("tokens", "token_count", "count"):
                    if isinstance(m.get(k), int):
                        audio_tokens = (audio_tokens if audio_tokens is not None else 0) + m[k]
                        break
    return input_tokens, audio_tokens


def parse_audio_response(payload: dict, text: str = "") -> TTSResult:
    """Decode the audio step of a response into raw PCM plus its format."""
    item = _find_audio_item(payload)
    if item is None:
        raise RuntimeError(f"Gemini TTS response has no audio step: {str(payload)[:300]}")
    raw = base64.b64decode(item["data"])
    if raw[:4] == b"RIFF":
        with wave.open(io.BytesIO(raw), "rb") as w:
            res = TTSResult(
                pcm=w.readframes(w.getnframes()),
                sample_rate=w.getframerate(),
                channels=w.getnchannels(),
                sample_width=w.getsampwidth(),
            )
    else:  # bare PCM (mime audio/L16 etc.)
        res = TTSResult(pcm=raw)
    if not res.pcm:
        raise RuntimeError("Gemini TTS returned an empty audio payload")
    res.input_tokens, res.output_audio_tokens = _usage_tokens(payload)
    if res.output_audio_tokens is None:
        res.output_audio_tokens = round(res.duration_seconds * AUDIO_TOKENS_PER_SECOND)
        res.tokens_estimated = True
    if res.input_tokens is None:
        res.input_tokens = math.ceil(len(text) / 4)
        res.tokens_estimated = True
    res.chunk_chars = [len(text)]
    return res


def chunk_text(text: str, limit: int = TTS_CHUNK_LIMIT) -> list[str]:
    """Pack paragraphs into chunks of at most `limit` chars, splitting an
    over-long paragraph at sentence boundaries (and a single over-long
    sentence at word boundaries as a last resort)."""
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    pieces: list[str] = []
    for para in paragraphs:
        if len(para) <= limit:
            pieces.append(para)
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", para):
            while len(sentence) > limit:
                cut = sentence.rfind(" ", 0, limit)
                cut = cut if cut > 0 else limit
                pieces.append(sentence[:cut].strip())
                sentence = sentence[cut:].strip()
            if sentence:
                pieces.append(sentence)

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        sep = "\n\n" if current else ""
        if len(current) + len(sep) + len(piece) <= limit:
            current = current + sep + piece
        else:
            if current:
                chunks.append(current)
            current = piece
    if current:
        chunks.append(current)
    return chunks


def _log_usage(action: str, res: TTSResult) -> None:
    """Record one request in api_usage_log. Non-fatal."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from usage_logger import log_usage
        log_usage(
            app="lotus_lane", action=action, model=f"google:{GEMINI_TTS_MODEL}",
            input_tokens=res.input_tokens, output_tokens=res.output_audio_tokens,
            cost_usd=res.cost_usd,
            metadata={"chars": sum(res.chunk_chars), "voice": GEMINI_TTS_VOICE,
                      "audio_seconds": round(res.duration_seconds, 2),
                      "tokens_estimated": res.tokens_estimated},
        )
    except Exception as e:  # telemetry must never break a render
        print(f"[lotus_lane] usage_logger failed: {type(e).__name__}: {e}", file=sys.stderr)


def synthesize_chunk(text: str, *, voice: str = GEMINI_TTS_VOICE, style: str | None = None,
                     key: str | None = None, attempts: int = 3, timeout: float = 300,
                     log_action: str | None = None) -> TTSResult:
    """One request. Retries transport errors, 429 and 5xx; other 4xx is fatal."""
    vertex = backend(key) == "vertex"
    if not vertex:
        key = key if key is not None else api_key()
        if not key:
            raise RuntimeError("GEMINI_API_KEY not set")
    last_err: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            if vertex:
                r = httpx.post(
                    VERTEX_TTS_URL.format(project=vertex_project(), model=GEMINI_TTS_MODEL),
                    headers={"Authorization": f"Bearer {_vertex_token()}",
                             "Content-Type": "application/json"},
                    json=build_vertex_request(text, voice),
                    timeout=timeout,
                )
            else:
                r = httpx.post(
                    GEMINI_TTS_URL,
                    headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                    json=build_request(text, voice, style),
                    timeout=timeout,
                )
        except httpx.TransportError as e:
            last_err = e
        else:
            if r.status_code < 400:
                body = r.json()
                res = parse_audio_response(vertex_to_payload(body) if vertex else body, text)
                if log_action:
                    _log_usage(log_action, res)
                return res
            last_err = RuntimeError(f"Gemini TTS {r.status_code}: {r.text[:300]}")
            if r.status_code < 500 and r.status_code != 429:
                raise last_err
        if attempt < attempts:
            wait = 5 * attempt
            print(f"      TTS attempt {attempt}/{attempts} failed ({last_err}); retrying in {wait}s...")
            time.sleep(wait)
    raise RuntimeError(f"Gemini TTS failed after {attempts} attempts: {last_err}")


def synthesize(text: str, *, voice: str = GEMINI_TTS_VOICE, style: str | None = None,
               key: str | None = None, limit: int = TTS_CHUNK_LIMIT,
               log_action: str | None = None, timeout: float = 300,
               verbose: bool = False) -> TTSResult:
    """Chunk, synthesize every chunk, and join the PCM."""
    chunks = chunk_text(text, limit)
    if not chunks:
        raise ValueError("nothing to synthesize")
    total: TTSResult | None = None
    for i, chunk in enumerate(chunks, 1):
        if verbose and len(chunks) > 1:
            print(f"      chunk {i}/{len(chunks)} ({len(chunk)} chars)...")
        res = synthesize_chunk(chunk, voice=voice, style=style, key=key,
                               log_action=log_action, timeout=timeout)
        if total is None:
            total = res
            continue
        if (res.sample_rate, res.channels, res.sample_width) != (
                total.sample_rate, total.channels, total.sample_width):
            raise RuntimeError("Gemini TTS chunks returned mismatched audio formats")
        total.pcm += res.pcm
        total.input_tokens += res.input_tokens
        total.output_audio_tokens += res.output_audio_tokens
        total.tokens_estimated = total.tokens_estimated or res.tokens_estimated
        total.requests += 1
        total.chunk_chars += res.chunk_chars
    return total


def _ffmpeg(ffmpeg_path: str | None) -> str:
    found = ffmpeg_path or shutil.which("ffmpeg")
    if not found:
        raise RuntimeError("ffmpeg not found")
    return found


def write_mp3(res: TTSResult, out_path: Path, *, ffmpeg_path: str | None = None,
              bitrate: str = "128k") -> Path:
    """Encode the PCM to MP3 (44.1 kHz stereo, CBR) with one ffmpeg call.

    44.1 kHz stereo matches the silence and music clips the callers join
    this audio with, so their concat steps see one format."""
    out_path = Path(out_path)
    with tempfile.TemporaryDirectory(prefix="gemini_tts_") as tmp:
        wav_path = Path(tmp) / "voice.wav"
        with wave.open(str(wav_path), "wb") as w:
            w.setnchannels(res.channels)
            w.setsampwidth(res.sample_width)
            w.setframerate(res.sample_rate)
            w.writeframes(res.pcm)
        subprocess.run(
            [_ffmpeg(ffmpeg_path), "-y", "-loglevel", "error", "-i", str(wav_path),
             "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-b:a", bitrate,
             str(out_path)],
            check=True,
        )
    return out_path


def synthesize_to_mp3(text: str, out_path: Path, *, voice: str = GEMINI_TTS_VOICE,
                      style: str | None = None, key: str | None = None,
                      log_action: str | None = None, ffmpeg_path: str | None = None,
                      timeout: float = 300, verbose: bool = False) -> TTSResult:
    res = synthesize(text, voice=voice, style=style, key=key, log_action=log_action,
                     timeout=timeout, verbose=verbose)
    write_mp3(res, out_path, ffmpeg_path=ffmpeg_path)
    return res
