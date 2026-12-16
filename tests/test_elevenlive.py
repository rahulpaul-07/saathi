"""Live ElevenLabs runs (saathi.evaluation.elevenlive), checked offline: all calls go to respx."""

import json
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import SecretStr

from saathi.config import Settings
from saathi.elevenlabs import STT_PATH, ElevenLabsClient
from saathi.evaluation.demoset import load_clip_set
from saathi.evaluation.elevenlive import (
    CORE,
    LatencyCell,
    bench_clips,
    bench_plan,
    bench_report,
    bench_row,
    bench_stem,
    latency_plan,
    latency_report,
    latency_texts,
    latin_only,
    main,
    manifest_template,
    premade_voices,
    read_manifest,
    recordings_report,
    run_bench,
    run_latency,
    run_recordings,
    suggested_voices_line,
)
from saathi.speech import SpeechError
from wavs import make_wav

ROOT = Path(__file__).resolve().parent.parent
CLIPS = ROOT / "demo/clip_set.json"
BASE = "https://el.test"


def settings() -> Settings:
    return Settings(
        speech_provider="elevenlabs", elevenlabs_api_key=SecretStr("xi"), elevenlabs_base_url=BASE
    )


def pcm(seconds: float = 0.5, rate: int = 24000) -> bytes:
    return b"\x10\x00" * int(seconds * rate)


def test_bench_uses_the_twenty_core_clips_and_prices_them() -> None:
    clips = bench_clips(CLIPS)
    assert len(clips) == 20 and {c.lang for c in clips} == set(CORE)
    plan = bench_plan(clips, "eleven_v3")
    assert plan["calls"] == 60 and plan["credits_estimate"] > 0
    flash = bench_plan(clips, "eleven_flash_v2_5")
    assert flash["credits_estimate"] < plan["credits_estimate"]


@respx.mock
async def test_bench_sends_the_language_once_and_leaves_it_out_once(tmp_path: Path) -> None:
    clip = next(c for c in bench_clips(CLIPS) if c.id == "kn-bakery")
    respx.post(f"{BASE}/v1/text-to-speech/FrqU7HVGE3hmWhZVXReZ").mock(
        return_value=httpx.Response(200, content=pcm())
    )
    seen: list[bytes] = []

    def stt(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        if b'name="language_code"' in request.content:
            return httpx.Response(200, json={"text": clip.text, "language_code": "kan"})
        return httpx.Response(200, json={"text": "ಮೂರನೇ", "language_code": "tam"})

    respx.post(f"{BASE}{STT_PATH}").mock(side_effect=stt)
    eleven = ElevenLabsClient(settings())
    http = httpx.AsyncClient(base_url=BASE)
    rows = await run_bench(eleven, http, [clip], tmp_path, "scribe_v1")
    await eleven.aclose()
    await http.aclose()

    assert len(seen) == 2
    assert [b'name="language_code"' in body for body in seen] == [True, False]
    row = rows[0]
    assert row.forced_diff == [] and row.auto_diff and row.auto_lang == "tam"
    assert (tmp_path / "kn-bakery.wav").exists()
    report = bench_report(rows, "eleven_v3", "scribe_v1")
    assert "| Exact match, strict rule | 1 of 1 | 0 of 1 |" in report
    assert "Detected language wrong on 1 of 1: kn-bakery." in report


@respx.mock
async def test_bench_reuses_cached_audio(tmp_path: Path) -> None:
    clip = bench_clips(CLIPS)[0]
    (tmp_path / f"{clip.id}.wav").write_bytes(make_wav(0.5))
    tts = respx.post(url__regex=rf"{BASE}/v1/text-to-speech/.*")
    respx.post(f"{BASE}{STT_PATH}").mock(
        return_value=httpx.Response(200, json={"text": clip.text, "language_code": "ben"})
    )
    eleven = ElevenLabsClient(settings())
    http = httpx.AsyncClient(base_url=BASE)
    await run_bench(eleven, http, [clip], tmp_path, "scribe_v1")
    await eleven.aclose()
    await http.aclose()
    assert not tts.called


def test_latency_plan_counts_flash_at_half_price() -> None:
    texts = latency_texts(CLIPS, ["kn"])
    full = latency_plan(texts, ["eleven_v3"], 2)
    half = latency_plan(texts, ["eleven_flash_v2_5"], 2)
    assert full["calls"] == 2 and half["credits_estimate"] * 2 in (
        full["credits_estimate"] - 1,
        full["credits_estimate"],
        full["credits_estimate"] + 1,
    )


@respx.mock
async def test_latency_records_a_refused_language_after_one_call() -> None:
    texts = {"kn": "ಮೂರನೇ ಕ್ರಾಸ್"}
    route = respx.post(f"{BASE}/v1/text-to-speech/v-kn/stream")
    route.side_effect = [
        httpx.Response(200, content=b"abc"),
        httpx.Response(200, content=b"abc"),
        httpx.Response(400, json={"detail": {"status": "x", "message": "language not supported"}}),
    ]
    http = httpx.AsyncClient(base_url=BASE)
    ok = await run_latency(http, texts, ["eleven_v3"], 2, {"kn": "v-kn"})
    refused = await run_latency(http, texts, ["eleven_flash_v2_5"], 2, {"kn": "v-kn"})
    await http.aclose()
    assert ok[0].status == 200 and len(ok[0].first_byte_ms) == 2
    assert refused[0].status == 400 and refused[0].error == "language not supported"
    assert route.call_count == 3
    report = latency_report([*ok, *refused], 2)
    assert "refused (HTTP 400): language not supported" in report


def test_latency_report_shows_median_first_byte_and_total() -> None:
    cell = LatencyCell("m", "kn", 200, first_byte_ms=[300, 100, 200], total_ms=[900, 700, 800])
    assert "| m | 200 / 800 |" in latency_report([cell], 3)


def test_manifest_template_round_trips(tmp_path: Path) -> None:
    clips = load_clip_set(CLIPS)
    (tmp_path / "manifest.csv").write_text(manifest_template(clips, ["hi"], "s2"), "utf-8")
    rows = read_manifest(tmp_path / "manifest.csv", {c.id for c in clips})
    assert len(rows) == 5 and all(r.speaker == "s2" and r.file.startswith("s2-hi") for r in rows)


def test_manifest_rejects_unknown_clips_and_missing_columns(tmp_path: Path) -> None:
    path = tmp_path / "manifest.csv"
    path.write_text("file,clip_id,speaker,phone,place\na.wav,nope,s1,,\n", "utf-8")
    with pytest.raises(ValueError, match="unknown clip id"):
        read_manifest(path, {"kn-bakery"})
    path.write_text("file,clip_id\na.wav,kn-bakery\n", "utf-8")
    with pytest.raises(ValueError, match="lacks column"):
        read_manifest(path, {"kn-bakery"})


class FakeProvider:
    def __init__(self, text: str | None) -> None:
        self.text = text
        self.languages: list[str] = []

    async def transcribe(self, audio: bytes, filename: str, language_code: str) -> str:
        self.languages.append(language_code)
        if self.text is None:
            raise SpeechError("down", 503)
        return self.text

    async def synthesize(self, *args: object, **kwargs: object) -> bytes:  # pragma: no cover
        raise NotImplementedError

    async def aclose(self) -> None:  # pragma: no cover
        pass


async def test_recordings_give_every_provider_the_same_file_and_survive_an_error(
    tmp_path: Path,
) -> None:
    clips = {c.id: c for c in load_clip_set(CLIPS)}
    (tmp_path / "s1-kn-bakery.wav").write_bytes(make_wav(0.5))
    (tmp_path / "manifest.csv").write_text(
        "file,clip_id,speaker,phone,place\ns1-kn-bakery.wav,kn-bakery,s1,Redmi,street\n", "utf-8"
    )
    recs = read_manifest(tmp_path / "manifest.csv", set(clips))
    good, down = FakeProvider(clips["kn-bakery"].text), FakeProvider(None)
    rows = await run_recordings({"elevenlabs": good, "gnani": down}, clips, recs, tmp_path)
    assert good.languages == ["kn-IN"] and down.languages == ["kn-IN"]
    assert rows[0].diffs == {"elevenlabs": [], "gnani": ["error 503"]}
    report = recordings_report(rows)
    assert "| kn | 1 of 1 / 1 of 1 | 0 of 1 / 0 of 1 |" in report


def test_latin_only_accepts_only_the_listed_loanwords() -> None:
    assert latin_only(["landmark missing: स्कूल", "landmark extra: school"])
    assert not latin_only(["landmark missing: मंदिर", "landmark extra: temple"])
    assert not latin_only([])


def test_dry_runs_send_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    with respx.mock(assert_all_called=False) as mock:
        assert main(["bench"], root=ROOT) == 0
        assert main(["latency", "--langs", "kn"], root=ROOT) == 0
        assert not mock.calls
    out = capsys.readouterr().out
    assert "dry run: nothing sent" in out
    plan = json.loads("{" + out.split("{", 1)[1].split("}", 1)[0] + "}")
    assert {"calls", "credits_estimate"} <= set(plan)


def test_sheet_rejects_an_unknown_language() -> None:
    with pytest.raises(SystemExit):
        main(["sheet", "--langs", "xx"], root=ROOT)


def test_premade_voices_skip_library_voices_and_suggest_one_for_all() -> None:
    body = {
        "voices": [
            {"voice_id": "lib1", "name": "Kannada Narrator", "category": "professional"},
            {"voice_id": "p1", "name": "Roger - Laid-Back", "category": "premade"},
            {"voice_id": "p2", "name": "Sarah - Mature", "category": "premade"},
        ]
    }
    voices = premade_voices(body)
    assert voices == [("p1", "Roger - Laid-Back"), ("p2", "Sarah - Mature")]
    assert suggested_voices_line(voices, ["hi", "kn"]) == "SAATHI_ELEVENLABS_VOICES=hi=p2,kn=p2"
    assert suggested_voices_line([("p1", "Roger")], ["kn"]) == "SAATHI_ELEVENLABS_VOICES=kn=p1"
    assert suggested_voices_line([], ["kn"]) == ""


def test_latin_landmark_ignores_case() -> None:
    # Scribe wrote "School" inside one Kannada sentence on 2026-12-16.
    assert latin_only(["landmark missing: ಸ್ಕೂಲ್", "landmark extra: School"])


def test_forced_only_run_prices_and_reports_one_pass() -> None:
    clips = bench_clips(CLIPS)
    both, one = bench_plan(clips, "eleven_flash_v2_5"), bench_plan(clips, "eleven_flash_v2_5", True)
    assert one["calls"] == 40 and one["credits_estimate"] < both["credits_estimate"]
    clip = next(c for c in clips if c.id == "kn-apartment")
    row = bench_row(clip, "ಬ್ಲ್ಯಾಕ್ ಎರಡು, ಮೂರನೇ ಮಹಡಿ, ಫ್ಲಾಟ್ ಹನ್ನೆರಡು", 900)
    report = bench_report([row], "eleven_flash_v2_5", "scribe_v1", "2026-12-16", "kn=abc")
    assert "Language detected" not in report
    assert "one premade voice (abc) for every language" in report
    assert (
        "What Scribe wrote on the misses:" in report
        and "- kn-apartment (language passed)" in report
    )


def test_each_tts_model_gets_its_own_results_file() -> None:
    assert bench_stem("eleven_v3") == "elevenlabs_bench"
    assert bench_stem("eleven_flash_v2_5") == "elevenlabs_bench_eleven_flash_v2_5"


def test_report_rescores_a_saved_run_offline(tmp_path: Path) -> None:
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo/clip_set.json").write_bytes(CLIPS.read_bytes())
    results = tmp_path / "eval/results"
    results.mkdir(parents=True)
    clip = next(c for c in bench_clips(CLIPS) if c.id == "kn-mixed")
    heard = "ಅಣ್ಣ, ಫೋರ್ತ್ ಕ್ರಾಸ್, ಥರ್ಡ್ ಮೇನ್, ಗೇಟ್ ನಂಬರ್ ಒನ್, School ಎದುರು."
    saved = {
        "date": "2026-12-16",
        "tts_model": "eleven_v3",
        "stt_model": "scribe_v1",
        "voices": "kn=abc",
        "rows": [
            {"id": clip.id, "forced": heard, "forced_ms": 1, "auto": clip.text,
             "auto_lang": "kan", "auto_ms": 1}
        ],
    }  # fmt: skip
    (results / "elevenlabs_bench.json").write_text(json.dumps(saved), "utf-8")
    with respx.mock(assert_all_called=False) as mock:
        assert main(["report"], root=tmp_path) == 0
        assert not mock.calls
    report = (results / "elevenlabs_bench.md").read_text("utf-8")
    assert "| Counting a right landmark in Latin script | 1 of 1 | 1 of 1 |" in report
