import base64
import json

import pytest

from briefing.audio import chunk_key
from briefing.audio import realtime
from briefing.audio.providers import make_provider
from briefing.cli import main

TEXT = "OpenAI's model costs $1.25, not $2.50."
PCM = b"\x01\x00\xff\xff"
PART = {"response_id": "r1", "item_id": "i1", "output_index": 0, "content_index": 0}


class FakeSocket:
    def __init__(self, events):
        self.events = iter(events)
        self.sent = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def send(self, value):
        self.sent.append(json.loads(value))

    def recv(self, *, timeout):
        assert timeout > 0
        return json.dumps(next(self.events))


def events(voice="cedar", text=TEXT, data=PCM, status="completed"):
    return [
        {"type": "session.created"},
        {"type": "session.updated", "session": {"audio": {"output": {
            "voice": voice, "format": {"type": "audio/pcm", "rate": 24000}
        }}}},
        {"type": "conversation.item.done"},
        {"type": "response.created", "response": {"id": "r1"}},
        {"type": "response.output_audio.delta", **PART, "delta": base64.b64encode(data[:1]).decode()},
        {"type": "response.output_audio.delta", **PART, "delta": base64.b64encode(data[1:]).decode()},
        {"type": "response.output_audio_transcript.done", **PART, "transcript": text},
        {"type": "response.output_audio.done", **PART},
        {"type": "response.done", "response": {"id": "r1", "status": status}},
    ]


@pytest.fixture
def provider(cfg):
    cfg.secrets.openai_api_key = "offline-test-key"
    return make_provider(cfg)


def wire(monkeypatch, sequence):
    sock = FakeSocket(sequence)
    calls = []

    def connect(uri, **kwargs):
        calls.append((uri, kwargs))
        return sock

    monkeypatch.setattr(realtime, "connect", connect)
    return sock, calls


def test_factory_and_wire_protocol(provider, monkeypatch):
    sock, calls = wire(monkeypatch, events())
    assert provider.name == "openai-realtime"
    assert provider.model == "gpt-realtime-2.1-mini"
    assert provider.synthesize(TEXT, "cedar", "warm and clear") == PCM
    assert sock.closed
    assert calls[0][0] == "wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1-mini"
    assert calls[0][1]["additional_headers"] == {"Authorization": "Bearer offline-test-key"}
    update, item, response = sock.sent
    assert update["session"]["audio"]["output"] == {
        "format": {"type": "audio/pcm", "rate": 24000}, "voice": "cedar"
    }
    assert update["session"]["audio"]["input"]["turn_detection"] is None
    assert "warm and clear" in update["session"]["instructions"]
    assert item["item"]["content"] == [{"type": "input_text", "text": TEXT}]
    assert response["response"]["output_modalities"] == ["audio"]


@pytest.mark.parametrize("output,status,match", [
    (b"", "completed", "empty or malformed"),
    (b"\x01", "completed", "empty or malformed"),
    (PCM, "failed", "did not complete"),
    (PCM, "incomplete", "did not complete"),
    (PCM, "cancelled", "did not complete"),
])
def test_no_partial_or_malformed_audio(provider, monkeypatch, output, status, match):
    sock, calls = wire(monkeypatch, events(data=output, status=status))
    with pytest.raises(realtime.RealtimeTTSError, match=match):
        provider.synthesize(TEXT, "cedar", "style")
    assert sock.closed and len(calls) == 1


def test_interrupted_response_not_cached(provider, monkeypatch):
    sock, _ = wire(monkeypatch, events()[:-1])
    with pytest.raises(realtime.RealtimeTTSError, match="synthesis failed"):
        provider.synthesize(TEXT, "cedar", "style")
    assert sock.closed


def test_api_error(provider, monkeypatch):
    wire(monkeypatch, events()[:4] + [{"type": "error", "error": {"code": "rate_limit_exceeded"}}])
    with pytest.raises(realtime.RealtimeTTSError, match="rate_limit_exceeded"):
        provider.synthesize(TEXT, "cedar", "style")


def test_wrong_voice_or_format(provider, monkeypatch):
    wire(monkeypatch, events(voice="marin"))
    with pytest.raises(realtime.RealtimeTTSError, match="requested voice"):
        provider.synthesize(TEXT, "cedar", "style")


def test_no_transcript(provider, monkeypatch):
    wire(monkeypatch, [e for e in events() if e["type"] != "response.output_audio_transcript.done"])
    with pytest.raises(realtime.RealtimeTTSError, match="parts do not match"):
        provider.synthesize(TEXT, "cedar", "style")


def test_material_number_change_blocked(provider, monkeypatch):
    wire(monkeypatch, events(text=TEXT.replace("1.25", "1.75")))
    with pytest.raises(realtime.RealtimeTTSError, match="differs"):
        provider.synthesize(TEXT, "cedar", "style")


def test_transcript_formatting_only():
    realtime.verify_transcript("OpenAI’s model costs $1,250.00, not $2.50.",
                               "openai's model costs $1250.00 not $2.50!")
    for original, altered in [("No change.", "Change."),
                              ("GPT-4.1", "GPT-4"),
                              ("-5%", "5%"),
                              ("$1.25", "$125"), (".5", "5"), ("9:30", "9 30"), ("1–2", "1 2")]:
        with pytest.raises(realtime.RealtimeTTSError, match="differs"):
            realtime.verify_transcript(original, altered)


def test_old_cache_key_separate():
    args = ("cedar", "style", TEXT)
    assert chunk_key("openai", "gpt-4o-mini-tts", *args) != chunk_key(
        "openai-realtime", "gpt-realtime-2.1-mini", *args
    )


def test_mismatched_model_rejected(cfg):
    cfg.secrets.openai_api_key = "offline-test-key"
    cfg.settings.audio.model = "gpt-4o-mini-tts"
    with pytest.raises(ValueError, match="requires a gpt-realtime model"):
        make_provider(cfg)
    cfg.settings.audio.provider = "openai"
    cfg.settings.audio.model = "gpt-realtime-2.1-mini"
    with pytest.raises(ValueError, match="audio.provider: openai-realtime"):
        make_provider(cfg)


def test_realtime_requires_key(cfg):
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        make_provider(cfg)


def test_two_host_voice_sample_cli(project, monkeypatch):
    from briefing.cli import SAMPLE_LINES
    monkeypatch.chdir(project)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test-key")
    sockets = [FakeSocket(events("cedar", SAMPLE_LINES["lead"])),
               FakeSocket(events("marin", SAMPLE_LINES["counterpoint"]))]
    remaining = iter(sockets)
    monkeypatch.setattr(realtime, "connect", lambda *a, **kw: next(remaining))
    encoded = []

    def fake_encode(data, path, **kwargs):
        assert data == PCM
        encoded.append(path.name)
        path.write_bytes(b"fake MP3")

    monkeypatch.setattr("briefing.audio.pcm.encode_mp3", fake_encode)
    assert main(["voice-sample"]) == 0
    assert encoded == ["lead-cedar.mp3", "counterpoint-marin.mp3"]
    assert all(s.closed for s in sockets)
    assert [s.sent[0]["session"]["audio"]["output"]["voice"] for s in sockets] == ["cedar", "marin"]


def test_pipeline_stops_new_batches_after_bad_transcript(cfg, monkeypatch):
    from briefing import audio as audio_stage
    from briefing.pipeline import run_pipeline
    from datetime import date

    cfg.secrets.openai_api_key = "offline-test-key"
    cfg.settings.audio.concurrency = 1
    monkeypatch.setattr(audio_stage, "make_provider", make_provider)
    first = FakeSocket(events(text="This is not the requested script."))
    calls = []
    def connect(*args, **kwargs):
        calls.append(1)
        return first
    monkeypatch.setattr(realtime, "connect", connect)

    # The exact first voice depends on the generated fixture script; it is lead.
    with pytest.raises(realtime.RealtimeTTSError, match="differs"):
        run_pipeline(cfg, date(2026, 10, 12))
    assert len(calls) == 1
    assert not list((cfg.cache_dir / "audio").glob("*.pcm"))
    assert not list(cfg.public_dir.glob("episodes/*.mp3"))


def test_timeout_is_explicit(provider, monkeypatch):
    sock, _ = wire(monkeypatch, events())
    def timeout(**kwargs):
        raise TimeoutError
    monkeypatch.setattr(sock, "recv", timeout)
    with pytest.raises(realtime.RealtimeTTSError, match="timed out"):
        provider.synthesize(TEXT, "cedar", "style")
    assert sock.closed


def test_config_defaults_and_mismatch(cfg):
    from briefing.config import AudioConfig
    from pydantic import ValidationError

    fields = cfg.settings.audio.model_dump()
    fields.pop("model")
    fields.pop("price_per_minute")
    validated = AudioConfig.model_validate(fields)
    assert validated.model == "gpt-realtime-2.1-mini"
    assert validated.price_per_minute == 0.04
    with pytest.raises(ValidationError, match="requires a gpt-realtime model"):
        AudioConfig.model_validate({**fields, "model": "gpt-4o-mini-tts"})
    with pytest.raises(ValidationError, match="audio.provider: openai-realtime"):
        AudioConfig.model_validate({**fields, "provider": "openai", "model": "gpt-realtime-2.1-mini"})
