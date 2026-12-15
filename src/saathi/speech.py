"""The speech-provider seam: what a turn needs from speech to text and text to speech.

Saathi started on Gnani alone (`saathi.gnani`). ElevenLabs (`saathi.elevenlabs`) is the second
provider; `SAATHI_SPEECH_PROVIDER` picks one at start-up. Translation, fact extraction and the
safety checks do not change with the provider: the chips still come from the speaker's own words.
"""

from typing import Protocol


class SpeechError(Exception):
    """Upstream speech API failure. `status` is the upstream HTTP status, 0 for transport errors.

    Only the status reaches logs and responses; an upstream body may echo what was said.
    """

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class LiveSpeechUnavailable(SpeechError):
    """Live speech calls are switched off (kill switch or exhausted daily budget) and no request
    was sent. `reason` is a short machine-readable word for logs and the response code."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"live speech unavailable: {reason}")
        self.reason = reason


class SpeechClient(Protocol):
    """Speech to text and text to speech, as one turn uses them.

    `language_code` is the BCP-47 code in `saathi.languages` (for example "kn-IN"); each provider
    maps it to its own form. `voice` is the Gnani voice name from the same table; a provider with
    its own voice catalogue may ignore it. `synthesize` returns a WAV file.
    """

    async def transcribe(self, audio: bytes, filename: str, language_code: str) -> str: ...

    async def synthesize(
        self,
        text: str,
        language_code: str,
        voice: str,
        *,
        sample_rate: int = 24000,
        container: str = "wav",
    ) -> bytes: ...

    async def aclose(self) -> None: ...
