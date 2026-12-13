"""Gemini TTS: request shape, WAV parsing, chunking, cost, and caller wiring.

All HTTP is mocked; no test reaches Google.
"""

import base64
import io
import shutil
import struct
import sys
import wave
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "pipeline"))

import gemini_tts  # noqa: E402
import usage_logger  # noqa: E402


def _wav_bytes(n_frames=2400, rate=24_000, channels=1, width=2, value=1000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(struct.pack("<h", value) * n_frames * channels)
    return buf.getvalue()


def _response(wav=None, usage=True, audio_tokens=None):
    wav = wav if wav is not None else _wav_bytes()
    body = {
        "status": "completed",
        "steps": [{"type": "model_output", "content": [
            {"type": "audio", "mime_type": "audio/wav",
             "data": base64.b64encode(wav).decode()},
        ]}],
    }
    if usage:
        body["usage"] = {
            "total_input_tokens": 28,
            "output_tokens_by_modality": [
                {"modality": "audio", "tokens": audio_tokens if audio_tokens is not None else 216}],
        }
    return body


def _http(status=200, body=None, text=""):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = body if body is not None else _response()
    r.text = text
    return r


# ---------------------------------------------------------------- request

def test_request_shape_with_style():
    body = gemini_tts.build_request("Hello there.", "Sulafat", "Warm and slow")
    assert body == {
        "model": "gemini-3.8-flash-tts",
        "input": [{"type": "user_input", "content": [{
            "type": "text", "text": "Hello there.",
            "annotations": [{"type": "speech_metadata", "style": "Warm and slow"}],
        }]}],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": "Sulafat"}]},
    }


def test_request_shape_without_style_has_no_annotations():
    body = gemini_tts.build_request("Hi.")
    item = body["input"][0]["content"][0]
    assert "annotations" not in item
    assert body["generation_config"]["speech_config"][0]["voice"] == gemini_tts.GEMINI_TTS_VOICE
    assert gemini_tts.GEMINI_TTS_VOICE == "Sulafat"


def test_synthesize_chunk_posts_to_interactions_with_key_header():
    with patch.object(gemini_tts.httpx, "post", return_value=_http()) as post:
        res = gemini_tts.synthesize_chunk("Hello.", key="k-test", style="Warm")
    url = post.call_args.args[0]
    kwargs = post.call_args.kwargs
    assert url == "https://generativelanguage.googleapis.com/v1beta/interactions"
    assert kwargs["headers"]["x-goog-api-key"] == "k-test"
    assert "Authorization" not in kwargs["headers"]
    assert kwargs["json"]["input"][0]["content"][0]["text"] == "Hello."
    assert res.output_audio_tokens == 216


def test_missing_key_raises(monkeypatch):
    # Without a key the default is now vertex; the guard is for aistudio.
    monkeypatch.setenv("GEMINI_TTS_BACKEND", "aistudio")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        gemini_tts.synthesize_chunk("Hello.")


def test_4xx_is_fatal_without_retry():
    with patch.object(gemini_tts.httpx, "post", return_value=_http(400, text="bad")) as post, \
            patch.object(gemini_tts.time, "sleep"):
        with pytest.raises(RuntimeError, match="400"):
            gemini_tts.synthesize_chunk("Hello.", key="k")
    assert post.call_count == 1


def test_5xx_and_429_retry_then_succeed():
    seq = [_http(503, text="busy"), _http(429, text="slow"), _http()]
    with patch.object(gemini_tts.httpx, "post", side_effect=seq) as post, \
            patch.object(gemini_tts.time, "sleep"):
        res = gemini_tts.synthesize_chunk("Hello.", key="k")
    assert post.call_count == 3
    assert res.pcm


# ---------------------------------------------------------------- parsing

def test_parse_wav_strips_header_and_reads_format():
    wav = _wav_bytes(n_frames=24_000)  # 1 second
    assert wav[:4] == b"RIFF" and len(wav) == 44 + 48_000
    res = gemini_tts.parse_audio_response(_response(wav), "Hello.")
    assert len(res.pcm) == 48_000
    assert (res.sample_rate, res.channels, res.sample_width) == (24_000, 1, 2)
    assert res.duration_seconds == pytest.approx(1.0)
    assert res.input_tokens == 28 and res.output_audio_tokens == 216
    assert res.tokens_estimated is False


def test_parse_bare_pcm_uses_default_format():
    pcm = b"\x01\x00" * 12_000
    res = gemini_tts.parse_audio_response(_response(pcm))
    assert res.pcm == pcm and res.duration_seconds == pytest.approx(0.5)


def test_parse_without_usage_estimates_and_flags_it():
    res = gemini_tts.parse_audio_response(_response(_wav_bytes(n_frames=48_000), usage=False), "x" * 40)
    assert res.output_audio_tokens == 50  # 2 s * 25 tokens/s
    assert res.input_tokens == 10
    assert res.tokens_estimated is True


def test_parse_no_audio_step_raises():
    with pytest.raises(RuntimeError, match="no audio"):
        gemini_tts.parse_audio_response({"steps": [{"content": [{"type": "text", "text": "x"}]}]})


# ---------------------------------------------------------------- chunking

def test_chunk_short_text_is_one_chunk():
    assert gemini_tts.chunk_text("One. Two.\n\nThree.") == ["One. Two.\n\nThree."]


def test_chunk_respects_limit_and_sentence_boundaries():
    sentence = "This is a sentence of moderate length that ends cleanly. "
    para = sentence * 120  # ~6,840 chars, one paragraph
    text = para + "\n\n" + para
    chunks = gemini_tts.chunk_text(text)
    assert len(chunks) >= 5
    assert all(len(c) <= gemini_tts.TTS_CHUNK_LIMIT for c in chunks)
    assert all(c.rstrip().endswith(".") for c in chunks)
    # nothing dropped
    assert "".join(chunks).replace("\n", "").replace(" ", "") == text.replace("\n", "").replace(" ", "")


def test_chunk_splits_an_overlong_sentence_at_words():
    text = ("word " * 1000).strip()  # 4,999 chars, no sentence end
    chunks = gemini_tts.chunk_text(text, limit=3000)
    assert len(chunks) == 2 and all(len(c) <= 3000 for c in chunks)
    assert " ".join(chunks).split() == text.split()


def test_synthesize_joins_pcm_across_chunks_and_sums_tokens():
    para = ("Short sentence here. " * 100).strip()  # ~2,100 chars
    text = "\n\n".join([para] * 3)
    with patch.object(gemini_tts.httpx, "post",
                      side_effect=[_http(body=_response(_wav_bytes(n_frames=24_000)))
                                   for _ in range(3)]) as post:
        res = gemini_tts.synthesize(text, key="k")
    assert post.call_count == 3
    assert res.requests == 3
    assert res.duration_seconds == pytest.approx(3.0)
    assert res.output_audio_tokens == 3 * 216
    assert res.input_tokens == 3 * 28


# ---------------------------------------------------------------- cost

def test_cost_before_2027_price_change():
    # 1M audio tokens at $9 + 1M input at $0.50
    assert usage_logger.gemini_tts_cost(1_000_000, 1_000_000, on=date(2026, 12, 31)) == pytest.approx(9.50)


def test_cost_from_2027_price_doubles():
    assert usage_logger.gemini_tts_cost(1_000_000, 1_000_000, on=date(2027, 1, 1)) == pytest.approx(19.00)


def test_cost_for_measured_sample():
    # The 2026-12-08 sample: 28 input tokens, 216 audio tokens.
    assert usage_logger.gemini_tts_cost(28, 216, on=date(2026, 12, 8)) == pytest.approx(0.001958)


def test_cost_unknown_tokens_is_none_not_zero():
    assert usage_logger.gemini_tts_cost(None, 100) is None
    assert usage_logger.gemini_tts_cost(10, None) is None


def test_openai_tts_pricing_removed():
    assert not hasattr(usage_logger, "openai_tts_cost")


# ---------------------------------------------------------------- MP3 encode

@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                    reason="ffmpeg not installed")
def test_write_mp3_produces_mp3_of_right_length(tmp_path):
    import subprocess
    res = gemini_tts.parse_audio_response(_response(_wav_bytes(n_frames=48_000)))
    out = gemini_tts.write_mp3(res, tmp_path / "x.mp3")
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_name",
         "-of", "default=nw=1", str(out)], capture_output=True, text=True, check=True).stdout
    assert "codec_name=mp3" in probe
    dur = float(probe.split("duration=")[1].split()[0])
    assert dur == pytest.approx(2.0, abs=0.1)


# ---------------------------------------------------------------- callers

def test_no_caller_still_uses_openai_tts():
    for rel in ("pipeline/generate_podcast.py", "pipeline/hook_reel_generator.py", "usage_logger.py"):
        src = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        assert "audio/speech" not in src, rel
        assert "\"tts-1" not in src and "openai_tts_cost" not in src, rel


def test_podcast_uses_gemini_voice_and_style(tmp_path):
    import generate_podcast as gp
    with patch.object(gemini_tts, "synthesize_to_mp3") as s2m:
        gp.synthesize_tts("Hello.", tmp_path / "a.mp3")
    kwargs = s2m.call_args.kwargs
    assert kwargs["voice"] == "Sulafat"
    assert kwargs["style"] == gp.PODCAST_TTS_STYLE
    assert kwargs["log_action"] == "podcast_tts"
    assert gp.VOICE_MODEL == f"google:{gemini_tts.GEMINI_TTS_MODEL}:{gemini_tts.GEMINI_TTS_VOICE}"


def test_podcast_dry_run_cost_estimate_is_positive():
    import generate_podcast as gp
    cost = gp.estimate_tts_cost(7000, gp.estimate_duration_seconds(7000))
    assert 0 < cost < 0.5


def test_hook_reel_generate_tts_routes_to_gemini(tmp_path, monkeypatch):
    import hook_reel_generator as hr
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    with patch.object(gemini_tts, "synthesize_to_mp3") as s2m:
        ok = hr.generate_tts("Hello.", tmp_path / "a.mp3", style="Slow")
    assert ok is True
    kwargs = s2m.call_args.kwargs
    assert kwargs["voice"] == "Sulafat" and kwargs["style"] == "Slow"
    assert kwargs["log_action"] == "hook_reel_tts"


def test_hook_reel_without_key_stays_silent(tmp_path, monkeypatch):
    import hook_reel_generator as hr
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with patch.object(gemini_tts, "synthesize_to_mp3") as s2m:
        assert hr.generate_tts("Hello.", tmp_path / "a.mp3") is False
    s2m.assert_not_called()


# --- vertex backend (2026-12-13: AI Studio prepaid credits ran out) ---------

def _vertex_response(wav: bytes, prompt_tokens=7, audio_tokens=70):
    return {"candidates": [{"content": {"role": "model", "parts": [
                {"inlineData": {"mimeType": "audio/wav",
                                "data": base64.b64encode(wav).decode()}}]}}],
            "usageMetadata": {"promptTokenCount": prompt_tokens,
                              "candidatesTokenCount": audio_tokens,
                              "candidatesTokensDetails": [{"modality": "AUDIO",
                                                           "tokenCount": audio_tokens}]}}


def test_backend_selection(monkeypatch):
    monkeypatch.delenv("GEMINI_TTS_BACKEND", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert gemini_tts.backend() == "vertex"
    assert gemini_tts.backend("k") == "aistudio"
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert gemini_tts.backend() == "aistudio"
    monkeypatch.setenv("GEMINI_TTS_BACKEND", "vertex")
    assert gemini_tts.backend("k") == "vertex"


def test_vertex_request_carries_voice_and_no_style():
    body = gemini_tts.build_vertex_request("Hello.", "Sulafat")
    assert body["contents"][0]["parts"][0]["text"] == "Hello."
    assert body["generationConfig"]["responseModalities"] == ["AUDIO"]
    assert body["generationConfig"]["speechConfig"]["voiceConfig"][
        "prebuiltVoiceConfig"]["voiceName"] == "Sulafat"
    assert "systemInstruction" not in body  # Vertex rejects it for this model


def test_vertex_response_decodes_through_the_shared_parser():
    wav = _wav_bytes(n_frames=24_000)
    res = gemini_tts.parse_audio_response(
        gemini_tts.vertex_to_payload(_vertex_response(wav)), "Hello.")
    assert res.duration_seconds == pytest.approx(1.0)
    assert (res.input_tokens, res.output_audio_tokens) == (7, 70)
    assert res.tokens_estimated is False


def test_vertex_chunk_posts_to_the_project_with_a_bearer_token(monkeypatch):
    monkeypatch.setenv("GEMINI_TTS_BACKEND", "vertex")
    monkeypatch.setenv("GEMINI_TTS_PROJECT", "proj-x")
    monkeypatch.setattr(gemini_tts, "_vertex_token", lambda: "tok")
    resp = MagicMock(status_code=200)
    resp.json.return_value = _vertex_response(_wav_bytes())
    with patch.object(gemini_tts.httpx, "post", return_value=resp) as post:
        res = gemini_tts.synthesize_chunk("Hello.", style="warm")
    url = post.call_args.args[0]
    assert "/projects/proj-x/" in url and url.endswith(":generateContent")
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer tok"
    assert res.pcm
