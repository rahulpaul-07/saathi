"""ElevenLabs client: request shapes, WAV wrapping, retries, error hygiene and provider choice.

No network: every call goes to respx. The live numbers are in eval/results/provider_benchmark.md.
"""

import io
import wave

import httpx
import pytest
import respx
from pydantic import SecretStr, ValidationError

from saathi.app import make_speech_client
from saathi.audio import wav_duration_s
from saathi.config import Settings
from saathi.elevenlabs import (
    DEFAULT_VOICES,
    STT_PATH,
    ElevenLabsClient,
    ElevenLabsError,
    base_language,
    parse_voices,
    pcm_to_wav,
)
from saathi.gnani import GnaniClient, LiveSpeechUnavailable
from saathi.languages import LANGUAGES
from saathi.pipeline import RecordingRejectedError, run_turn
from saathi.speech import SpeechError

BASE = "https://el.test"


def settings(**extra: object) -> Settings:
    return Settings(
        speech_provider="elevenlabs",
        elevenlabs_api_key=SecretStr("xi"),
        elevenlabs_base_url=BASE,
        **extra,  # type: ignore[arg-type]
    )


class Sleeps:
    def __init__(self) -> None:
        self.waits: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


@pytest.fixture
def sleeps() -> Sleeps:
    return Sleeps()


@pytest.fixture
def client(sleeps: Sleeps) -> ElevenLabsClient:
    return ElevenLabsClient(settings(), sleep=sleeps, retry_wait_s=0.5)


def pcm(seconds: float, rate: int = 24000) -> bytes:
    return b"\x00\x00" * int(seconds * rate)


def tts_route(voice: str) -> respx.Route:
    return respx.post(f"{BASE}/v1/text-to-speech/{voice}")


# --- speech to text -----------------------------------------------------------------------


@respx.mock
async def test_transcribe_sends_key_model_and_the_known_language(client: ElevenLabsClient) -> None:
    route = respx.post(f"{BASE}{STT_PATH}").mock(
        return_value=httpx.Response(200, json={"text": "ಗೇಟ್ ನಂಬರ್ ಎರಡು", "language_code": "kan"})
    )
    assert await client.transcribe(b"RIFF", "turn.wav", "kn-IN") == "ಗೇಟ್ ನಂಬರ್ ಎರಡು"
    request = route.calls.last.request
    assert request.headers["xi-api-key"] == "xi"
    body = request.content
    # The language is always sent: auto-detection put a Kannada benchmark clip into Tamil.
    assert b'name="language_code"' in body and b"\r\n\r\nkn\r\n" in body
    assert b'name="model_id"' in body and b"scribe_v1" in body
    assert b'name="tag_audio_events"' in body and b"false" in body
    assert b'name="file"; filename="turn.wav"' in body


@respx.mock
async def test_a_response_without_text_is_an_error(client: ElevenLabsClient) -> None:
    respx.post(f"{BASE}{STT_PATH}").mock(return_value=httpx.Response(200, json={"detail": "x"}))
    with pytest.raises(ElevenLabsError):
        await client.transcribe(b"x", "a.wav", "hi-IN")


def test_base_language_drops_the_region() -> None:
    assert base_language("kn-IN") == "kn"
    assert base_language("EN") == "en"


# --- text to speech -----------------------------------------------------------------------


@respx.mock
async def test_synthesize_uses_the_languages_own_voice_and_returns_a_wav(
    client: ElevenLabsClient,
) -> None:
    route = tts_route(DEFAULT_VOICES["hi"]).mock(return_value=httpx.Response(200, content=pcm(0.5)))
    # The Gnani voice name the pipeline passes is ignored; ElevenLabs has its own catalogue.
    audio = await client.synthesize("गेट नंबर 2", "hi-IN", "Nalini")
    assert wav_duration_s(audio) == pytest.approx(0.5)
    request = route.calls.last.request
    assert request.url.params["output_format"] == "pcm_24000"
    # Hindi uses Flash: it measured as well as eleven_v3 there, and is faster.
    assert b'"model_id":"eleven_flash_v2_5"' in request.content.replace(b" ", b"")


@respx.mock
async def test_bengali_and_kannada_keep_eleven_v3(client: ElevenLabsClient) -> None:
    # Flash audio in these two was not understood on 0 of 10 clips (2026-12-16).
    for lang in ("bn", "kn"):
        route = tts_route(DEFAULT_VOICES[lang]).mock(
            return_value=httpx.Response(200, content=pcm(0.1))
        )
        await client.synthesize("x", f"{lang}-IN", "v")
        assert b'"model_id":"eleven_v3"' in route.calls.last.request.content.replace(b" ", b"")
    assert client.model_for("en-IN") == client.model_for("hi") == "eleven_flash_v2_5"
    assert client.model_for("ta-IN") == "eleven_v3"  # not measured with Flash: the safe default


def test_tts_model_override_per_language(sleeps: Sleeps) -> None:
    client = ElevenLabsClient(
        settings(SAATHI_ELEVENLABS_TTS_MODELS="hi=eleven_v3,ta=eleven_flash_v2_5"), sleep=sleeps
    )
    assert client.model_for("hi-IN") == "eleven_v3"
    assert client.model_for("ta-IN") == "eleven_flash_v2_5"
    assert client.model_for("en-IN") == "eleven_flash_v2_5"
    with pytest.raises(ValueError, match="SAATHI_ELEVENLABS_TTS_MODELS"):
        ElevenLabsClient(settings(SAATHI_ELEVENLABS_TTS_MODELS="kn"), sleep=sleeps)


@respx.mock
async def test_voice_override_from_settings(sleeps: Sleeps) -> None:
    client = ElevenLabsClient(settings(SAATHI_ELEVENLABS_VOICES="kn=myvoice"), sleep=sleeps)
    route = tts_route("myvoice").mock(return_value=httpx.Response(200, content=pcm(0.1)))
    await client.synthesize("x", "kn-IN", "Saanvi")
    assert route.called


def test_every_saathi_language_has_a_default_voice() -> None:
    assert set(DEFAULT_VOICES) == set(LANGUAGES)


async def test_unsupported_audio_formats_are_refused_before_any_request(
    client: ElevenLabsClient,
) -> None:
    with pytest.raises(ElevenLabsError):
        await client.synthesize("x", "hi-IN", "v", sample_rate=8000)
    with pytest.raises(ElevenLabsError):
        await client.synthesize("x", "hi-IN", "v", container="mp3")


def test_pcm_to_wav_writes_a_mono_16_bit_header() -> None:
    wav = pcm_to_wav(pcm(0.5, 16000), 16000)
    with wave.open(io.BytesIO(wav)) as reader:
        assert (reader.getnchannels(), reader.getsampwidth(), reader.getframerate()) == (
            1,
            2,
            16000,
        )
    assert wav_duration_s(wav) == pytest.approx(0.5)
    with pytest.raises(SpeechError):
        pcm_to_wav(b"\x00\x00\x00", 16000)  # half a sample is not audio


@pytest.mark.parametrize("spec", ["kn", "=v", "kn="])
def test_bad_voice_entries_are_refused(spec: str) -> None:
    with pytest.raises(ValueError):
        parse_voices(spec)


def test_blank_voice_entries_are_ignored() -> None:
    assert parse_voices(" , kn = a ,") == {"kn": "a"}


# --- retries and error hygiene (same rules as the Gnani client) ---------------------------


@respx.mock
async def test_one_retry_after_a_5xx(client: ElevenLabsClient, sleeps: Sleeps) -> None:
    route = respx.post(f"{BASE}{STT_PATH}").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json={"text": "ok"})]
    )
    assert await client.transcribe(b"x", "a.wav", "en-IN") == "ok"
    assert route.call_count == 2 and sleeps.waits == [0.5]


@respx.mock
@pytest.mark.parametrize("failure", [httpx.Response(429), httpx.Response(401)])
async def test_rate_limits_and_client_errors_are_not_retried(
    client: ElevenLabsClient, sleeps: Sleeps, failure: httpx.Response
) -> None:
    route = respx.post(f"{BASE}{STT_PATH}").mock(side_effect=[failure])
    with pytest.raises(ElevenLabsError) as info:
        await client.transcribe(b"x", "a.wav", "en-IN")
    assert route.call_count == 1 and sleeps.waits == []
    assert info.value.status == failure.status_code


@respx.mock
async def test_errors_never_carry_the_response_body(
    client: ElevenLabsClient, caplog: pytest.LogCaptureFixture
) -> None:
    respx.post(f"{BASE}{STT_PATH}").mock(return_value=httpx.Response(422, text="gate number 2"))
    with pytest.raises(ElevenLabsError) as info:
        await client.transcribe(b"x", "a.wav", "en-IN")
    assert "gate number 2" not in str(info.value)
    assert "gate number 2" not in caplog.text


@respx.mock
async def test_the_public_budget_gate_runs_before_every_attempt() -> None:
    def closed() -> None:
        raise LiveSpeechUnavailable("budget")

    client = ElevenLabsClient(settings(), before_attempt=closed)
    route = respx.post(f"{BASE}{STT_PATH}")
    with pytest.raises(LiveSpeechUnavailable):
        await client.transcribe(b"x", "a.wav", "en-IN")
    assert not route.called


# --- provider choice ----------------------------------------------------------------------


def test_gnani_stays_the_default_provider() -> None:
    plain = Settings(gnani_api_key=SecretStr("k"))
    assert plain.speech_provider == "gnani"
    assert isinstance(make_speech_client(plain), GnaniClient)


def test_elevenlabs_is_chosen_by_setting() -> None:
    assert isinstance(make_speech_client(settings()), ElevenLabsClient)


@pytest.mark.parametrize(
    "fields",
    [
        {"speech_provider": "elevenlabs", "gnani_api_key": SecretStr("k")},
        {"speech_provider": "gnani", "elevenlabs_api_key": SecretStr("xi")},
    ],
)
def test_the_chosen_provider_must_have_a_key(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(**fields)  # type: ignore[arg-type]


# --- through a whole turn -----------------------------------------------------------------


class EchoTranslator:
    def translate(self, text: str, src: str, tgt: str) -> str:
        return text


@respx.mock
async def test_a_turn_runs_end_to_end_on_elevenlabs(client: ElevenLabsClient) -> None:
    # Code-mixed, as Scribe writes it: English address words in Latin script inside Hindi.
    respx.post(f"{BASE}{STT_PATH}").mock(
        return_value=httpx.Response(200, json={"text": "तीसरे cross, पांचवे main, gate number चार"})
    )
    tts_route(DEFAULT_VOICES["kn"]).mock(return_value=httpx.Response(200, content=pcm(0.5)))
    result = await run_turn(b"RIFF", "hi", "kn", client, EchoTranslator())
    assert {(f.kind, f.value) for f in result.facts} >= {
        ("cross", "3"),
        ("main", "5"),
        ("gate", "4"),
    }
    assert wav_duration_s(result.audio) == pytest.approx(0.5)


@respx.mock
async def test_a_rejected_recording_maps_to_the_same_pipeline_error(
    client: ElevenLabsClient,
) -> None:
    respx.post(f"{BASE}{STT_PATH}").mock(return_value=httpx.Response(400))
    with pytest.raises(RecordingRejectedError):
        await run_turn(b"RIFF", "hi", "kn", client, EchoTranslator())
