"""Live ElevenLabs measurements through Saathi's own client. Each one spends credits.

Three runs, each planned and priced first (--dry-run is the default; --yes really sends):

- bench: the 20 core-language clips of demo/clip_set.json, spoken by ElevenLabs and transcribed
  twice from the same audio, once the way the app does it (language passed, through
  ElevenLabsClient) and once with Scribe detecting the language. The 2026-12-15 benchmark could
  only do the second; this run shows what passing the language changes.
- latency: time to the first audio byte and to the last, per text to speech model and language,
  on the streaming endpoint. A model that refuses a language is recorded with its status.
- recordings: people reading clip-set sentences into a phone (eval/audio/recordings, never
  committed). Every provider with a key transcribes the same file, so unlike the synthetic runs
  both recognisers hear the same audio.

Results go to eval/results/elevenlabs_*.json and .md. The API key is read from ELEVENLABS_API_KEY
(.env works); nothing here logs it or a response body.
"""

import argparse
import asyncio
import csv
import json
import os
import statistics
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from saathi.config import Settings
from saathi.elevenlabs import DEFAULT_VOICES, STT_PATH, TTS_PATH, ElevenLabsClient, parse_voices
from saathi.evaluation.demoset import SetClip, compare_facts, load_clip_set
from saathi.facts import extract_facts
from saathi.languages import LANGUAGES
from saathi.speech import SpeechClient, SpeechError

CORE = ("bn", "en", "hi", "kn")
TTS_MODELS = ("eleven_v3", "eleven_multilingual_v2", "eleven_flash_v2_5")
# Flash is billed at half a credit per character; the others at one (ElevenLabs pricing page).
CREDITS_PER_CHAR = {"eleven_flash_v2_5": 0.5}
# Scribe is billed by audio length; a 4-6 s clip cost 20-80 credits in the 2026-12-15 run.
STT_CREDITS_ESTIMATE = 60
ISO3 = {
    "bn": "ben", "en": "eng", "hi": "hin", "kn": "kan", "te": "tel",
    "ta": "tam", "ml": "mal", "mr": "mar", "gu": "guj", "pa": "pan",
}  # fmt: skip
# English loanword -> the native spellings the clip cards use for it (seen in the 2026-12-15 run).
LATIN_SAME: dict[str, tuple[str, ...]] = {
    "school": ("स्कूल", "ಸ್ಕೂಲ್", "স্কুল"),
    "bus stop": ("बस स्टॉप", "বাস স্টপ"),
    "pharmacy": ("फार्मेसी", "ফার্মেসি"),
}
MANIFEST_COLUMNS = ("file", "clip_id", "speaker", "phone", "place")


def latin_only(diff: Sequence[str]) -> bool:
    """True when every difference is a landmark that is the same word in Latin script (any case:
    Scribe wrote "School" in one Kannada sentence)."""
    missing = [
        d.removeprefix("landmark missing: ") for d in diff if d.startswith("landmark missing")
    ]
    extra = [d.removeprefix("landmark extra: ") for d in diff if d.startswith("landmark extra")]
    if not diff or len(missing) + len(extra) != len(diff) or len(missing) != len(extra):
        return False
    return all(
        any(m.startswith(n) for n in LATIN_SAME.get(e.lower(), ()))
        for m, e in zip(missing, extra, strict=True)
    )


def verdict(diff: Sequence[str]) -> str:
    if not diff:
        return "MATCH"
    return ("Latin landmark: " if latin_only(diff) else "MISMATCH: ") + "; ".join(diff)


def score(clip: SetClip, transcript: str) -> list[str]:
    return compare_facts(clip.expected, extract_facts(transcript, clip.lang))


def ms_since(t0: float) -> int:
    return round((time.perf_counter() - t0) * 1000)


async def scribe_auto(
    http: httpx.AsyncClient, audio: bytes, filename: str, model: str
) -> tuple[str, str]:
    """Scribe with no language given: (text, detected ISO 639-3 code). The app never does this;
    it is the comparison point the earlier benchmark was stuck with."""
    response = await http.post(
        STT_PATH,
        files={"file": (filename, audio)},
        data={"model_id": model, "tag_audio_events": "false"},
    )
    if response.status_code != 200:
        raise SpeechError(f"speech to text error {response.status_code}", response.status_code)
    body = response.json()
    return str(body.get("text", "")), str(body.get("language_code", ""))


# --- bench --------------------------------------------------------------------------------------


@dataclass
class BenchRow:
    id: str
    lang: str
    expected: str
    forced: str
    forced_ms: int
    forced_diff: list[str]
    # None when the run was --forced-only (no detected-language transcription).
    auto: str | None = None
    auto_lang: str | None = None
    auto_ms: int | None = None
    auto_diff: list[str] | None = None


def bench_clips(clip_path: Path) -> list[SetClip]:
    return [c for c in load_clip_set(clip_path) if c.lang in CORE]


def bench_plan(
    clips: Sequence[SetClip], tts_model: str, forced_only: bool = False
) -> dict[str, Any]:
    chars = sum(len(c.text) for c in clips)
    tts = round(chars * CREDITS_PER_CHAR.get(tts_model, 1.0))
    passes = 1 if forced_only else 2
    stt = passes * len(clips) * STT_CREDITS_ESTIMATE
    return {
        "tts_model": tts_model,
        "clips": len(clips),
        "calls": (1 + passes) * len(clips),
        "credits_estimate": tts + stt,
        "note": "audio already in the cache for this model is not generated again",
    }


def bench_stem(tts_model: str) -> str:
    """eleven_v3 keeps the original file name; other models get their own, so runs never collide."""
    return "elevenlabs_bench" if tts_model == "eleven_v3" else f"elevenlabs_bench_{tts_model}"


def bench_row(
    clip: SetClip,
    forced: str,
    forced_ms: int,
    auto: str | None = None,
    auto_lang: str | None = None,
    auto_ms: int | None = None,
) -> BenchRow:
    return BenchRow(
        id=clip.id,
        lang=clip.lang,
        expected=", ".join(f"{e.kind} {e.value}" for e in clip.expected),
        forced=forced,
        forced_ms=forced_ms,
        forced_diff=score(clip, forced),
        auto=auto,
        auto_lang=auto_lang,
        auto_ms=auto_ms,
        auto_diff=None if auto is None else score(clip, auto),
    )


async def run_bench(
    eleven: ElevenLabsClient,
    http: httpx.AsyncClient,
    clips: Sequence[SetClip],
    audio_dir: Path,
    stt_model: str,
    forced_only: bool = False,
) -> list[BenchRow]:
    audio_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for clip in clips:
        wav_path = audio_dir / f"{clip.id}.wav"
        if not wav_path.exists():
            wav_path.write_bytes(await eleven.synthesize(clip.text, clip.lang, voice=""))
        audio = wav_path.read_bytes()
        t0 = time.perf_counter()
        forced = await eleven.transcribe(audio, wav_path.name, LANGUAGES[clip.lang].gnani_code)
        forced_ms = ms_since(t0)
        if forced_only:
            rows.append(bench_row(clip, forced, forced_ms))
            print(f"  {clip.id}: {verdict(rows[-1].forced_diff)[:5]}")
            continue
        t0 = time.perf_counter()
        auto, auto_lang = await scribe_auto(http, audio, wav_path.name, stt_model)
        rows.append(bench_row(clip, forced, forced_ms, auto, auto_lang, ms_since(t0)))
        print(f"  {clip.id}: forced {verdict(rows[-1].forced_diff)[:5]}, auto {auto_lang}")
    return rows


def rescore(data: dict[str, Any], clips: dict[str, SetClip]) -> list[BenchRow]:
    """Rows of a saved run scored again from their transcripts with today's extractor and rules."""
    return [
        bench_row(
            clips[r["id"]],
            r["forced"],
            r["forced_ms"],
            r.get("auto"),
            r.get("auto_lang"),
            r.get("auto_ms"),
        )  # fmt: skip
        for r in data["rows"]
    ]


def voice_summary(voices: str) -> str:
    """How the run's SAATHI_ELEVENLABS_VOICES reads in a report."""
    chosen = set(parse_voices(voices).values()) if voices else set()
    if not chosen:
        return "the Voice Library defaults in `saathi/elevenlabs.py`"
    if len(chosen) == 1:
        return f"one premade voice ({chosen.pop()}) for every language, so non-native accents"
    return voices


def bench_report(
    rows: Sequence[BenchRow], tts_model: str, stt_model: str, run_date: str = "", voices: str = ""
) -> str:
    n = len(rows)
    both = all(r.auto_diff is not None for r in rows)

    def ok(diff: list[str] | None, latin: bool) -> bool:
        return diff is not None and (not diff or (latin and latin_only(diff)))

    def count(latin: bool, auto: bool) -> str:
        return f"{sum(ok(r.auto_diff if auto else r.forced_diff, latin) for r in rows)} of {n}"

    how = (
        "twice from the same file: with the language passed, as the app does, and with Scribe "
        "left to detect it"
        if both
        else "once, with the language passed, as the app does"
    )
    voice_note = f" Voices: {voice_summary(voices)}."
    lines = [
        f"# ElevenLabs through Saathi's client, core languages, {tts_model} "
        f"({run_date or date.today().isoformat()})",
        "",
        "Generated by `scripts/elevenlabs_eval.py bench` (rescored offline by `report`). The 20 "
        f"core-language clips of `demo/clip_set.json`, spoken by ElevenLabs ({tts_model}) and "
        f"transcribed by Scribe ({stt_model}) {how}. Synthetic speech, no noise.{voice_note}",
        "",
    ]
    if both:
        wrong = [r.id for r in rows if r.auto_lang != ISO3[r.lang]]
        lines += [
            "| | Language passed (the app) | Language detected |",
            "|---|---|---|",
            f"| Exact match, strict rule | {count(False, False)} | {count(False, True)} |",
            f"| Counting a right landmark in Latin script | {count(True, False)} | "
            f"{count(True, True)} |",
            f"| Median transcription time | {median([r.forced_ms for r in rows])} ms | "
            f"{median([r.auto_ms or 0 for r in rows])} ms |",
            "",
            f"Detected language wrong on {len(wrong)} of {n}: {', '.join(wrong) or 'none'}.",
            "",
            "| id | expected | language passed | detected | language detected |",
            "|---|---|---|---|---|",
        ]
        lines += [
            f"| {r.id} | {r.expected} | {verdict(r.forced_diff)} | {r.auto_lang} | "
            f"{verdict(r.auto_diff or [])} |"
            for r in rows
        ]
    else:
        lines += [
            "| | Language passed (the app) |",
            "|---|---|",
            f"| Exact match, strict rule | {count(False, False)} |",
            f"| Counting a right landmark in Latin script | {count(True, False)} |",
            f"| Median transcription time | {median([r.forced_ms for r in rows])} ms |",
            "",
            "| id | expected | language passed |",
            "|---|---|---|",
        ]
        lines += [f"| {r.id} | {r.expected} | {verdict(r.forced_diff)} |" for r in rows]
    misses = [
        (r.id, label, text)
        for r in rows
        for label, text, diff in (
            ("language passed", r.forced, r.forced_diff),
            ("language detected", r.auto, r.auto_diff),
        )
        if diff and text is not None and not latin_only(diff)
    ]
    if misses:
        lines += ["", "What Scribe wrote on the misses:", ""]
        lines += [f"- {cid} ({label}): {text}" for cid, label, text in misses]
    return "\n".join(lines) + "\n"


def median(values: Sequence[int]) -> int | None:
    return round(statistics.median(values)) if values else None


# --- latency ------------------------------------------------------------------------------------


@dataclass
class LatencyCell:
    model: str
    lang: str
    status: int
    first_byte_ms: list[int] = field(default_factory=list)
    total_ms: list[int] = field(default_factory=list)
    error: str = ""


def latency_texts(clip_path: Path, langs: Sequence[str]) -> dict[str, str]:
    """One sentence per language: the clip set's street clip, so every language says the same."""
    texts = {c.lang: c.text for c in load_clip_set(clip_path) if c.type == "street"}
    return {lang: texts[lang] for lang in langs}


def latency_plan(texts: dict[str, str], models: Sequence[str], repeats: int) -> dict[str, Any]:
    credits = sum(
        len(t) * CREDITS_PER_CHAR.get(m, 1.0) * repeats for t in texts.values() for m in models
    )
    return {
        "calls": len(texts) * len(models) * repeats,
        "credits_estimate": round(credits),
        "note": "a model that refuses a language stops after one call",
    }


def error_message(body: bytes) -> str:
    """The short reason in an ElevenLabs error, which is about the request, never about speech."""
    try:
        detail = json.loads(body).get("detail")
    except (ValueError, AttributeError):
        return ""
    if isinstance(detail, dict):
        return str(detail.get("message", detail.get("status", "")))[:160]
    return str(detail or "")[:160]


async def time_tts(
    http: httpx.AsyncClient, voice: str, text: str, model: str
) -> tuple[int, int, int, str]:
    """(status, ms to first audio byte, ms to last byte, error) for one streamed request."""
    t0 = time.perf_counter()
    first = 0
    async with http.stream(
        "POST",
        TTS_PATH.format(voice_id=voice) + "/stream",
        params={"output_format": "mp3_44100_128"},
        json={"text": text, "model_id": model},
    ) as response:
        if response.status_code != 200:
            return response.status_code, 0, 0, error_message(await response.aread())
        async for chunk in response.aiter_bytes():
            if chunk and not first:
                first = ms_since(t0)
    return 200, first, ms_since(t0), ""


async def run_latency(
    http: httpx.AsyncClient,
    texts: dict[str, str],
    models: Sequence[str],
    repeats: int,
    voices: dict[str, str],
) -> list[LatencyCell]:
    cells = []
    for model in models:
        for lang, text in texts.items():
            cell = LatencyCell(model=model, lang=lang, status=200)
            for _ in range(repeats):
                status, first, total, error = await time_tts(http, voices[lang], text, model)
                if status != 200:
                    cell.status, cell.error = status, error
                    break
                cell.first_byte_ms.append(first)
                cell.total_ms.append(total)
            cells.append(cell)
            shown = median(cell.first_byte_ms) if cell.status == 200 else f"HTTP {cell.status}"
            print(f"  {model} {lang}: first byte {shown}")
    return cells


def latency_report(cells: Sequence[LatencyCell], repeats: int) -> str:
    models = list(dict.fromkeys(c.model for c in cells))
    langs = list(dict.fromkeys(c.lang for c in cells))
    by = {(c.model, c.lang): c for c in cells}

    def show(cell: LatencyCell) -> str:
        if cell.status != 200:
            return f"refused (HTTP {cell.status}){': ' + cell.error if cell.error else ''}"
        return f"{median(cell.first_byte_ms)} / {median(cell.total_ms)}"

    lines = [
        f"# Text to speech latency by model and language ({date.today().isoformat()})",
        "",
        "Generated by `scripts/elevenlabs_eval.py latency`. Streaming endpoint, mp3 at 44.1 kHz, "
        f"the clip set's street sentence per language, {repeats} runs each in a row from one "
        "machine; cells are the median ms to the first audio byte / to the last byte. Network "
        "time from where the run was made is included, so compare models with each other, not "
        "with other people's numbers.",
        "",
        "| model | " + " | ".join(langs) + " |",
        "|---|" + "---|" * len(langs),
    ]
    for model in models:
        lines.append(f"| {model} | " + " | ".join(show(by[(model, lang)]) for lang in langs) + " |")
    return "\n".join(lines) + "\n"


# --- recordings ---------------------------------------------------------------------------------


@dataclass
class Recording:
    file: str
    clip_id: str
    speaker: str
    phone: str
    place: str


@dataclass
class RecordingRow:
    file: str
    clip_id: str
    lang: str
    speaker: str
    phone: str
    place: str
    transcripts: dict[str, str]
    diffs: dict[str, list[str]]


def read_manifest(path: Path, clip_ids: set[str]) -> list[Recording]:
    """manifest.csv beside the audio; every row must name a file and a clip-set id."""
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = set(MANIFEST_COLUMNS) - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"{path.name} lacks column(s): {', '.join(sorted(missing))}")
        rows = [Recording(**{k: (r[k] or "").strip() for k in MANIFEST_COLUMNS}) for r in reader]
    unknown = sorted({r.clip_id for r in rows} - clip_ids)
    if unknown:
        raise ValueError(f"unknown clip id(s) in {path.name}: {', '.join(unknown)}")
    return rows


def manifest_template(clips: Sequence[SetClip], langs: Sequence[str], speaker: str) -> str:
    out = [",".join(MANIFEST_COLUMNS)]
    for c in clips:
        if c.lang in langs:
            out.append(f"{speaker}-{c.id}.wav,{c.id},{speaker},,")
    return "\n".join(out) + "\n"


def reading_sheet(clips: Sequence[SetClip], langs: Sequence[str]) -> str:
    lines = [
        "# Reading sheet",
        "",
        "Read each line once, as you would say it to a delivery rider on the phone: normal speed, "
        "no need to be careful. Mixing in English words the way you usually do is welcome. Save "
        "each recording as <your initials>-<id> (for example s1-kn-street).",
        "",
    ]
    for lang in langs:
        lines += [f"## {LANGUAGES[lang].name}", ""]
        lines += [f"- **{c.id}**: {c.text}" for c in clips if c.lang == lang]
        lines.append("")
    return "\n".join(lines)


async def run_recordings(
    providers: dict[str, SpeechClient],
    clips: dict[str, SetClip],
    recordings: Sequence[Recording],
    audio_dir: Path,
) -> list[RecordingRow]:
    rows = []
    for rec in recordings:
        clip = clips[rec.clip_id]
        audio = (audio_dir / rec.file).read_bytes()
        transcripts, diffs = {}, {}
        for name, provider in providers.items():
            try:
                text = await provider.transcribe(audio, rec.file, LANGUAGES[clip.lang].gnani_code)
            except SpeechError as exc:
                text, diff = "", [f"error {exc.status}"]
            else:
                diff = score(clip, text)
            transcripts[name], diffs[name] = text, diff
        rows.append(RecordingRow(
            file=rec.file, clip_id=rec.clip_id, lang=clip.lang, speaker=rec.speaker,
            phone=rec.phone, place=rec.place, transcripts=transcripts, diffs=diffs,
        ))  # fmt: skip
        print(f"  {rec.file}: " + ", ".join(f"{k} {verdict(v)[:5]}" for k, v in diffs.items()))
    return rows


def recordings_report(rows: Sequence[RecordingRow]) -> str:
    names = list(dict.fromkeys(k for r in rows for k in r.diffs))
    langs = sorted({r.lang for r in rows})
    speakers = len({r.speaker for r in rows})

    def count(name: str, subset: Sequence[RecordingRow], latin: bool) -> str:
        hit = sum(not r.diffs[name] or (latin and latin_only(r.diffs[name])) for r in subset)
        return f"{hit} of {len(subset)}"

    lines = [
        f"# Real voices: {len(rows)} phone recordings, {speakers} speakers "
        f"({date.today().isoformat()})",
        "",
        "Generated by `scripts/elevenlabs_eval.py recordings`. People read clip-set sentences "
        "into their own phones; every provider transcribed the same file with the language "
        "passed, as the app does. Strict rule, then counting a right landmark in Latin script.",
        "",
        "| language | " + " | ".join(names) + " |",
        "|---|" + "---|" * len(names),
    ]
    for lang in [*langs, "all"]:
        subset = [r for r in rows if lang in ("all", r.lang)]
        cells = [f"{count(n, subset, False)} / {count(n, subset, True)}" for n in names]
        lines.append(f"| {lang} | " + " | ".join(cells) + " |")
    lines += ["", "| file | phone | place | " + " | ".join(names) + " |",
              "|---|---|---|" + "---|" * len(names)]  # fmt: skip
    for r in rows:
        cells = [verdict(r.diffs[n]) for n in names]
        lines.append(f"| {r.file} | {r.phone} | {r.place} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


# --- voices -------------------------------------------------------------------------------------

# ElevenLabs' own voices, which every plan may use through the API. Voice Library voices (the
# defaults in saathi.elevenlabs) need a paid plan there: the free plan answers 402.
PREFERRED_PREMADE = ("Aria", "Sarah", "Laura", "Alice", "Matilda", "Jessica", "Lily", "Charlotte")


def premade_voices(body: dict[str, Any]) -> list[tuple[str, str]]:
    """(voice_id, name) of the account's premade voices, in the order the API lists them."""
    return [
        (str(v["voice_id"]), str(v.get("name", "")))
        for v in body.get("voices", [])
        if v.get("category") == "premade" and v.get("voice_id")
    ]


def suggested_voices_line(voices: Sequence[tuple[str, str]], langs: Sequence[str]) -> str:
    """One premade voice for every language, as a SAATHI_ELEVENLABS_VOICES line."""
    if not voices:
        return ""
    names = {name.split(" ")[0]: vid for vid, name in voices}
    pick = next((names[n] for n in PREFERRED_PREMADE if n in names), voices[0][0])
    return "SAATHI_ELEVENLABS_VOICES=" + ",".join(f"{lang}={pick}" for lang in langs)


# --- command line -------------------------------------------------------------------------------


def eleven_settings() -> Settings:
    # These runs need only the ElevenLabs key, whatever provider the app is set to use.
    os.environ["SAATHI_SPEECH_PROVIDER"] = "elevenlabs"
    return Settings()


def raw_http(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=settings.elevenlabs_base_url,
        timeout=settings.elevenlabs_timeout_s,
        headers={"xi-api-key": settings.elevenlabs_api_key.get_secret_value()},
    )


def write(results: Path, stem: str, data: Any, report: str) -> None:
    results.mkdir(parents=True, exist_ok=True)
    (results / f"{stem}.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    (results / f"{stem}.md").write_text(report, encoding="utf-8")
    print(f"wrote eval/results/{stem}.json and .md")


def confirm(plan: dict[str, Any], yes: bool) -> bool:
    print(json.dumps(plan, indent=1))
    if not yes:
        print("dry run: nothing sent. Add --yes to spend the credits above.")
    return yes


async def amain(args: argparse.Namespace, root: Path) -> int:
    clip_path = root / "demo/clip_set.json"
    results = root / "eval/results"
    if args.command == "sheet":
        langs = args.langs or list(CORE)
        clips = load_clip_set(clip_path)
        print(reading_sheet(clips, langs))
        print("--- manifest.csv ---")
        print(manifest_template(clips, langs, args.speaker), end="")
        return 0
    if args.command == "voices":
        http = raw_http(eleven_settings())
        try:
            response = await http.get("/v1/voices")
        finally:
            await http.aclose()
        if response.status_code != 200:
            raise SpeechError(f"voice list error {response.status_code}", response.status_code)
        premade = premade_voices(response.json())
        for vid, name in premade:
            print(f"{vid}  {name}")
        line = suggested_voices_line(premade, sorted(LANGUAGES))
        print(f"\nAdd to .env:\n{line}" if line else "no premade voices on this account")
        return 0
    if args.command == "report":
        clips_by_id = {c.id: c for c in load_clip_set(clip_path)}
        found = sorted(results.glob("elevenlabs_bench*.json"))
        if not found:
            print("no saved bench runs in eval/results")
            return 1
        for path in found:
            data = json.loads(path.read_text(encoding="utf-8"))
            if "voices" not in data:  # runs saved before the voices were recorded
                try:
                    data["voices"] = eleven_settings().elevenlabs_voices
                except ValueError:
                    data["voices"] = ""
            rows = rescore(data, clips_by_id)
            data["rows"] = [asdict(r) for r in rows]
            report = bench_report(
                rows, data["tts_model"], data["stt_model"], data["date"], data.get("voices", "")
            )
            write(results, path.stem, data, report)
        return 0
    if args.command == "bench":
        clips = bench_clips(clip_path)
        if args.tts_model:
            os.environ["ELEVENLABS_TTS_MODEL"] = args.tts_model
        tts_model = os.environ.get("ELEVENLABS_TTS_MODEL", "eleven_v3")
        if not confirm(bench_plan(clips, tts_model, args.forced_only), args.yes):
            return 0
        # One model for every clip, whatever the app's per-language choice is.
        os.environ["SAATHI_ELEVENLABS_TTS_MODELS"] = ",".join(f"{c}={tts_model}" for c in CORE)
        settings = eleven_settings()
        tts_model = settings.elevenlabs_tts_model
        eleven, http = ElevenLabsClient(settings), raw_http(settings)
        try:
            rows = await run_bench(
                eleven, http, clips, root / "eval/audio/elevenlabs_bench" / tts_model,
                settings.elevenlabs_stt_model, args.forced_only,
            )  # fmt: skip
        finally:
            await eleven.aclose()
            await http.aclose()
        data = {
            "date": date.today().isoformat(),
            "tts_model": tts_model,
            "stt_model": settings.elevenlabs_stt_model,
            "voices": settings.elevenlabs_voices,
            "rows": [asdict(r) for r in rows],
        }
        report = bench_report(
            rows, tts_model, settings.elevenlabs_stt_model, data["date"], data["voices"]
        )
        write(results, bench_stem(tts_model), data, report)
        return 0
    if args.command == "latency":
        texts = latency_texts(clip_path, args.langs or list(CORE))
        models = args.models or list(TTS_MODELS)
        if not confirm(latency_plan(texts, models, args.repeats), args.yes):
            return 0
        settings = eleven_settings()
        http = raw_http(settings)
        try:
            voices = {**DEFAULT_VOICES, **parse_voices(settings.elevenlabs_voices)}
            cells = await run_latency(http, texts, models, args.repeats, voices)
        finally:
            await http.aclose()
        data = {"date": date.today().isoformat(), "repeats": args.repeats,
                "cells": [asdict(c) for c in cells]}  # fmt: skip
        write(results, "elevenlabs_latency", data, latency_report(cells, args.repeats))
        return 0
    # recordings
    audio_dir = root / "eval/audio/recordings"
    clips_by_id = {c.id: c for c in load_clip_set(clip_path)}
    recordings = read_manifest(audio_dir / "manifest.csv", set(clips_by_id))
    settings = eleven_settings()
    providers: dict[str, SpeechClient] = {"elevenlabs": ElevenLabsClient(settings)}
    if settings.gnani_api_key.get_secret_value():
        from saathi.gnani import GnaniClient

        providers["gnani"] = GnaniClient(settings)
    plan = {
        "recordings": len(recordings),
        "providers": list(providers),
        "calls": len(recordings) * len(providers),
        "elevenlabs_credits_estimate": len(recordings) * STT_CREDITS_ESTIMATE,
    }
    if not confirm(plan, args.yes):
        for p in providers.values():
            await p.aclose()
        return 0
    try:
        heard = await run_recordings(providers, clips_by_id, recordings, audio_dir)
    finally:
        for p in providers.values():
            await p.aclose()
    data = {"date": date.today().isoformat(), "rows": [asdict(r) for r in heard]}
    write(results, "elevenlabs_recordings", data, recordings_report(heard))
    return 0


def main(argv: list[str] | None = None, *, root: Path) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("bench", "latency", "recordings"):
        p = sub.add_parser(name)
        p.add_argument("--yes", action="store_true", help="really send (spends credits)")
        if name == "bench":
            p.add_argument("--tts-model", help="default: ELEVENLABS_TTS_MODEL or eleven_v3")
            p.add_argument(
                "--forced-only", action="store_true", help="skip the detected-language pass"
            )
        if name == "latency":
            p.add_argument("--models", nargs="+", help=f"default: {' '.join(TTS_MODELS)}")
            p.add_argument("--langs", nargs="+", help=f"default: {' '.join(CORE)}")
            p.add_argument("--repeats", type=int, default=3)
    sub.add_parser("report", help="rescore saved bench runs offline (free, no credits)")
    sub.add_parser("voices", help="list the premade voices this key may use (free, no credits)")
    sheet = sub.add_parser("sheet", help="print a reading sheet and a manifest.csv template")
    sheet.add_argument("--langs", nargs="+", help=f"default: {' '.join(CORE)}")
    sheet.add_argument("--speaker", default="s1")
    args = parser.parse_args(argv)
    if getattr(args, "langs", None):
        unknown = [lang for lang in args.langs if lang not in LANGUAGES]
        if unknown:
            parser.error(f"unknown language(s): {', '.join(unknown)}")
    try:
        return asyncio.run(amain(args, root))
    except (SpeechError, ValueError, OSError) as exc:
        print(f"stopped: {exc}")
        return 1
