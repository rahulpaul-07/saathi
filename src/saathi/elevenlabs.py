"""Thin client for the ElevenLabs speech APIs: Scribe (speech to text) and text to speech.

Request shapes follow elevenlabs.io/docs/api-reference/speech-to-text/convert and
/text-to-speech/convert. Same contract as `saathi.gnani.GnaniClient`, so the pipeline, the public
budget gate and the error handling work unchanged (see `saathi.speech`).

Two choices that come from the provider benchmark (eval/results/provider_benchmark.md):

- The language is always sent. Saathi knows who is speaking which language, and on the benchmark
  Scribe's automatic language detection put one Kannada clip into Tamil script, which lost every
  fact in it. Sending it removes that failure mode; it was not re-measured through the API here.
- Scribe writes English address words in Latin script inside an Indic sentence (a Kannada clip
  came back as "ಅಣ್ಣ fourth cross third main gate number one school ಎದುರು"). The fact extractor
  already reads the Latin English word in any source language (`saathi.loanwords`), so cross, main
  and gate were all read; the landmark chip then shows "school" in Latin script.
"""

import asyncio
import io
import logging
import wave
from collections.abc import Awaitable, Callable

import httpx

from saathi.config import Settings
from saathi.loudness import normalize_or_passthrough
from saathi.speech import SpeechError

log = logging.getLogger(__name__)

STT_PATH = "/v1/speech-to-text"
TTS_PATH = "/v1/text-to-speech/{voice_id}"
RETRY_WAIT_S = 1.0
# Raw 16-bit mono PCM at these rates; anything else is refused before a request is made.
PCM_RATES = (16000, 22050, 24000, 44100)

# One native voice per language, each the voice the benchmark clips were made with (picked from the
# ElevenLabs voice library on 2026-12-15 by language label). Library voices may need a paid plan
# through the API; override any of them with SAATHI_ELEVENLABS_VOICES.
DEFAULT_VOICES: dict[str, str] = {
    "bn": "X6OHwH8jc33a0rtp18ly",
    "en": "Qt0JjmIPLokVf2q0ML7j",
    "hi": "19PfnPVFeLGm5WqtGCuz",
    "kn": "FrqU7HVGE3hmWhZVXReZ",
    "te": "OAuTp5xTXfv5rUXOVbiY",
    "gu": "6dSzvkcsQrGHqqwokyGp",
    "ml": "ofVWZnMIJqHkpcV7IBbM",
    "mr": "GaxR6t2hatuzSu3oijFW",
    "pa": "WzISoHpydvAl7sH7AsCH",
    "ta": "OlpibLCXEWiqq98PNHI7",
}


# Text to speech model per language. eleven_flash_v2_5 starts speaking in about 190 ms against
# 570-690 ms for eleven_v3 and finishes a sentence in 260-390 ms against 1.5-4.4 s, but on
# 2026-12-16 Scribe understood its Bengali and Kannada audio on 0 of 10 clips (eleven_v3: 10 of 10,
# eval/results/elevenlabs_bench*.md). The API accepted those requests without an error. So Flash
# is used only where it measured as well as eleven_v3: English and Hindi (5 of 5 each). Every other
# language uses Settings.elevenlabs_tts_model; SAATHI_ELEVENLABS_TTS_MODELS overrides per language.
FAST_TTS_MODEL = "eleven_flash_v2_5"
DEFAULT_TTS_MODELS: dict[str, str] = {"en": FAST_TTS_MODEL, "hi": FAST_TTS_MODEL}


class ElevenLabsError(SpeechError):
    """ElevenLabs API failure. `status` is the upstream HTTP status, 0 for transport errors."""


def base_language(language_code: str) -> str:
    """ "kn-IN" -> "kn": Scribe takes ISO 639-1 codes."""
    return language_code.split("-", 1)[0].lower()


def parse_voices(spec: str, setting: str = "SAATHI_ELEVENLABS_VOICES") -> dict[str, str]:
    """ "kn=abc,hi=def" -> {"kn": "abc", "hi": "def"}. Blank entries are ignored. Also reads
    SAATHI_ELEVENLABS_TTS_MODELS, which has the same shape (`setting` names it in errors)."""
    voices: dict[str, str] = {}
    for item in spec.split(","):
        if not item.strip():
            continue
        language, sep, voice = item.partition("=")
        if not sep or not language.strip() or not voice.strip():
            raise ValueError(f"bad {setting} entry: {item.strip()!r}")
        voices[language.strip()] = voice.strip()
    return voices


def pcm_to_wav(pcm: bytes, sample_rate: int) -> bytes:
    """Wrap raw 16-bit mono little-endian PCM in a WAV header."""
    if len(pcm) % 2:
        raise SpeechError("speech service returned invalid audio")
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return out.getvalue()


class ElevenLabsClient:
    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient | None = None,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        retry_wait_s: float = RETRY_WAIT_S,
        before_attempt: Callable[[], None] | None = None,
    ) -> None:
        self._sleep = sleep
        self._retry_wait_s = retry_wait_s
        # The public-mode budget and kill switch, called before every HTTP attempt (retries too).
        self._before_attempt = before_attempt
        self._stt_model = settings.elevenlabs_stt_model
        self._tts_model = settings.elevenlabs_tts_model
        self._tts_models = {
            **DEFAULT_TTS_MODELS,
            **parse_voices(settings.elevenlabs_tts_models, "SAATHI_ELEVENLABS_TTS_MODELS"),
        }
        self._voices = {**DEFAULT_VOICES, **parse_voices(settings.elevenlabs_voices)}
        self._client = client or httpx.AsyncClient(
            base_url=settings.elevenlabs_base_url,
            timeout=settings.elevenlabs_timeout_s,
            headers={"xi-api-key": settings.elevenlabs_api_key.get_secret_value()},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def voice_for(self, language_code: str) -> str:
        language = base_language(language_code)
        try:
            return self._voices[language]
        except KeyError:
            raise ElevenLabsError(f"no ElevenLabs voice configured for {language}") from None

    def model_for(self, language_code: str) -> str:
        return self._tts_models.get(base_language(language_code), self._tts_model)

    async def transcribe(self, audio: bytes, filename: str, language_code: str) -> str:
        response = await self._post(
            STT_PATH,
            files={"file": (filename, audio)},
            data={
                "model_id": self._stt_model,
                "language_code": base_language(language_code),
                # "(laughter)" and the like would reach the fact extractor as words.
                "tag_audio_events": "false",
            },
        )
        body = response.json()
        text = body.get("text")
        if not isinstance(text, str):
            raise ElevenLabsError("speech to text returned no text", response.status_code)
        return text

    async def synthesize(
        self,
        text: str,
        language_code: str,
        voice: str,
        *,
        sample_rate: int = 24000,
        container: str = "wav",
    ) -> bytes:
        """`voice` is the Gnani voice name the pipeline passes; ElevenLabs picks its own voice
        for the language instead (DEFAULT_VOICES and SAATHI_ELEVENLABS_VOICES)."""
        if sample_rate not in PCM_RATES:
            raise ElevenLabsError(f"unsupported sample rate {sample_rate}")
        if container != "wav":
            raise ElevenLabsError(f"unsupported container {container}")
        response = await self._post(
            TTS_PATH.format(voice_id=self.voice_for(language_code)),
            params={"output_format": f"pcm_{sample_rate}"},
            json={"text": text, "model_id": self.model_for(language_code)},
        )
        wav = pcm_to_wav(response.content, sample_rate)
        # Same loudness treatment as Gnani audio, so switching provider does not change volume.
        return await asyncio.to_thread(normalize_or_passthrough, wav)

    async def _post(self, path: str, **kwargs: object) -> httpx.Response:
        """One request, retried once after a timeout or a 5xx. A 429 is not retried: the caller
        backs off. Only the status is logged; the body may echo what was said."""
        for attempt in range(2):
            if self._before_attempt is not None:
                self._before_attempt()
            try:
                response = await self._client.post(path, **kwargs)  # type: ignore[arg-type]
            except httpx.TimeoutException as exc:
                log.warning("ElevenLabs timeout on %s (attempt %d)", path, attempt + 1)
                if attempt == 0:
                    await self._sleep(self._retry_wait_s)
                    continue
                raise ElevenLabsError("speech service timed out") from exc
            except httpx.HTTPError as exc:
                log.error("ElevenLabs transport error on %s: %s", path, type(exc).__name__)
                raise ElevenLabsError("speech service unreachable") from exc
            if response.status_code >= 500 and attempt == 0:
                log.warning("ElevenLabs %s -> %s (attempt 1), retrying", path, response.status_code)
                await self._sleep(self._retry_wait_s)
                continue
            if response.status_code != 200:
                log.error("ElevenLabs %s -> %s", path, response.status_code)
                raise ElevenLabsError(
                    f"speech service error {response.status_code}", response.status_code
                )
            return response
        raise AssertionError("unreachable: the loop returns or raises")  # pragma: no cover
