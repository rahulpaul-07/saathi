# Decisions

## Gnani endpoints
The docs index lists `/api/STT/speech-to-text` and `/api/TTS/tts-inference`, but the reference
pages and real calls use `POST /stt/v3` and `POST /api/v1/tts/inference`. Verified with a live
Bengali round trip.

## Audio from the browser
Prisma documents WAV, MP3, OGG, FLAC, AAC and M4A, not WebM. Only WAV is verified. The browser
will decode its recording and upload 16 kHz mono WAV, which avoids an ffmpeg dependency and gives
the server one fixed input format to validate.

## Translation stack pins
- `transformers==4.46.3`. Version 5.x breaks IndicTransToolkit 1.1.1 on import. 4.57.6 loads but
  the model's remote decoder code crashes with the KV cache on (`past_key_values[0][0]` is None),
  which forced `use_cache=False`. 4.46.3 works with the cache and produced identical Kannada
  output on three test sentences.
- `torch==2.9.1` from the official cu128 index; the 2.7 GB wheel is reused locally only through
  the manual workflow in the README. uv ignores `--find-links` when the lockfile pins a URL.
- Decoding defaults to greedy (`TRANSLATOR_NUM_BEAMS=1`). Beam search is a setting so slice 5 can
  compare greedy against beams on FLORES quality before either is trusted.

## Translator latency (measured on AC power)
Earlier benchmarks varied 30x between runs (greedy, 21 characters: 0.5 s and 15 s) while the
laptop was on battery. Re-measured on AC with the Windows "Best performance" mode: bn -> kn,
fp16 on the RTX 3050, greedy, KV cache on, 3 warm-ups excluded, 20 runs per sentence,
through `IndicTrans2Translator.translate`.

| Input    | Median | p95    |
|----------|--------|--------|
| 21 chars | 108 ms | 129 ms |
| 51 chars | 176 ms | 211 ms |
| 79 chars | 280 ms | 402 ms |

nvidia-smi during the run: GPU util up to 40%, SM clock up to 1732 MHz, 60 C max, so the model is
on the GPU and not thermally throttled. The 30x swings were therefore a power-state effect.
Record the power state with every later latency run. These are model-only numbers for one
language pair and exclude load time (about 12 s).

## Translation input limits
Text is capped at 2000 characters and split into sentences, translated as one batch. Unsupported
or identical language pairs are rejected at the boundary.

## Turn API (`POST /turn`)
- Multipart `audio` (16 kHz mono WAV) plus `src` and `tgt`; returns the transcript, the
  translation, base64 WAV audio and per-stage timings (`stt_ms`, `translate_ms`, `tts_ms`,
  `total_ms`). `total_ms` covers the three stages only, not the upload or the browser's own work,
  so the UI should also measure tap-to-playback itself.
- JSON with base64 audio rather than a binary body: one request carries text, audio and timings,
  and the 24 kHz clip is under 200 KB for a short sentence.
- Everything free is checked before anything paid: language pair, WAV header, size (2.5 MB) and
  duration (60 s, Prisma's limit). A bad request never spends credits.
- Status codes: 400 bad input, 413 too large, 422 no speech detected or an unreliable (looping) translation, told apart by `detail.code`, 429 our per-IP limit
  (default 10 turns a minute, `TURN_RATE_LIMIT_PER_MINUTE`), 503 Gnani is rate limiting us
  (retry), 502 any other Gnani failure. Upstream bodies are logged, never returned.
- The limiter is in memory and keyed on the socket IP, which is right for one process on one
  host. Behind a reverse proxy it would see only the proxy's address and needs a trusted
  forwarded-for header or a shared store.

## Gnani TTS returns a streaming WAV
Timbre responds with both WAV size fields set to 0xFFFFFFFF (verified on a live response).
`wave` reads that as 2^31 frames, and some browsers, iOS Safari in particular, may refuse it, so
`GnaniClient.synthesize` rewrites the sizes from the bytes received. Found because my own upload
validator rejected Gnani-made test audio as "longer than 60 seconds". Not yet tested in a real
phone browser; do that in slice 4.

## Gnani rate limits
Gnani returned 429 `RATE_LIMITED` on both STT and TTS when I made roughly four calls in under
ten seconds (two per turn, plus test-client calls). The limit itself is undocumented to me. The
eval harness in slice 5 must pace its calls and retry 429 with backoff.

## Startup warm-up
Loading takes about 12 s, and the first `generate()` adds about 2.5 s of one-time CUDA setup
(first live turn: 3.2 s translate vs 0.4 s afterwards). The app now loads and translates one
throwaway sentence at startup.

## Live turn timings (one-off, not a benchmark)
After warm-up, on AC power, real Gnani calls, short single-sentence turns:
STT 320-560 ms, translate 380-460 ms, TTS 680-860 ms, total 1.5-1.8 s (3 turns). Three turns
are an existence proof, not a distribution; slice 5 measures p50/p95 properly.

## Browser UI (slice 4)
- Plain ES modules with `// @ts-check` and JSDoc, strict `tsc --noEmit`, served by FastAPI
  `StaticFiles` mounted at `/` after the API routes (same origin, no CORS). `package.json` is
  dev-only (`typescript`, `@playwright/test`, `@types/node`, all pinned; nothing ships). TypeScript 7
  still provides the `tsc` command.
- Mounting at `/` means `GET /turn` now returns 404 instead of 405. `POST /turn` is unchanged.
- `.js` is registered as `text/javascript` at import: on Windows Python reads MIME types from the
  registry, where it can be `text/plain`, and browsers refuse ES modules served that way.
- WAV: `OfflineAudioContext(1, 1, 16000).decodeAudioData` decodes and resamples to 16 kHz, a second
  mono offline render mixes channels down, then PCM16 is written and clamped at 60 s (about 1.9 MB,
  under the 2.5 MB server cap).
- Retry policy lives in `retry.js` (pure) and `turn-client.js`: 503 and network errors or a 45 s
  timeout retry up to 3 times at about 1, 2, 4 s with +-25% jitter. Our own 429 is never auto
  retried. The recording `Blob` is held in `state.pending` until success or Discard; 400, 413 and
  422 drop it because resending cannot help.
- Double STT spend: a 503 means Gnani rate limited either STT or TTS. If it was TTS, the retry
  runs STT again and pays twice. A network timeout after the server finished does the same.
  Accepted; avoiding it needs a server-side cache keyed by recording hash or a split API.
- Tap-to-playback is measured in the browser from the stop tap (or Try again tap) to the audio
  element's `playing` event, so it includes WAV encoding, upload, the server stages and decoding.
- Transcripts and translations are set with `textContent` only. The Playwright test feeds
  `<b>heard</b>` and asserts it appears as literal text.
- Playwright check: `npm run e2e` starts the real app with a stub translator, uses Chromium's fake
  microphone and intercepts `/turn` (503, 503, 200; and 4x503 then Try again; and 429). It compares a
  SHA-256 of the WAV part of each request, because the multipart boundary differs per request.
  Chromium itself logs each 503 as a console error; those stubbed ones are filtered, anything else
  fails the test.
- Not verified yet: a real phone (Android Chrome with the insecure-origin flag), and playback of the
  Gnani-made WAV on iOS Safari.

## Runaway translations (found in the phone check)
- Root cause: Gnani misheard the first two words ("সেই শর্ট" for "হে ঈশ্বর"). Greedy decoding on that
  garbled input fell into a "ಆ ಚಿಕ್ಕ ಚಿಕ್ಕ ..." loop and ran to `max_length=256` (about 5.8 s, 1525
  characters), which then went to paid TTS (7.8 s). The ground-truth text translates correctly in
  0.7 s, so this is an STT error amplified by the decoding loop. Reproduced with the real model.
- Cap: `generate(max_new_tokens=min(2 * longest_input_tokens + 10, 256))`. Measured normal
  output/input token ratio is 0.9-1.2; the runaway is about 8x (256 tokens from 33). The input
  length is `input_ids.shape[1]` after tokenization (padded batch, so the longest sentence). 256 is
  the model's position limit and input truncation is unchanged. A separate length-ratio check is
  not needed: the cap makes a ratio above about 2x unreachable.
- Signal 1, EOS (in `IndicTrans2Translator.translate`): a row with no EOS id was cut off by the
  cap, so the translator raises `DegenerateTranslationError`. Checked per row, since shorter rows
  of a batch are padded. This model's decoder start token is also EOS (id 2), so column 0 is
  skipped; my first version checked the whole row and never fired (caught by the real-model test,
  and the fake-model unit tests now begin rows with the start token). Long legitimate sentences
  (64 and 69 input tokens, bn->kn and hi->ta) finish at about 1.0x with EOS, far below the cap.
- Signal 2, `guard.has_repeated_phrase` (any Translator's output, run by the pipeline): a phrase of
  1 to 3 words repeated 4 or more times consecutively, words split on whitespace with surrounding
  punctuation stripped. Three repeats ("না না না") are natural emphasis and pass; this also covers
  alternating loops and engines other than IndicTrans2.
- Either signal makes `run_turn` raise `UnreliableTranslationError(transcript)` before TTS, so no
  paid call is made. The event is logged with lengths and reason only, not text or audio.
- API: both 422s now carry a code so the UI can tell them apart:
  `{"code": "no_speech", "message": ...}` and
  `{"code": "unreliable_translation", "message": ..., "transcript": <STT text>}`. The transcript is
  untrusted; the UI renders it with `textContent`. The UI does not retry and drops the recording
  for both, and an unknown 422 code falls back to the no-speech message.
- Deferred: a repetition penalty or `no_repeat_ngram_size` would prevent the loop instead of
  detecting it, but it can hurt legitimate output (repeated words are normal in these languages).
  It waits for the slice 5 eval to measure the chrF cost. Beam search (4) happened not to loop on
  this one input; that is luck on one sample, not a guard.

## Evaluation harness (slice 5)
- chrF++ is sacrebleu `CHRF(word_order=2)` (pinned 2.6.0). Scores are corpus-level on the FLORES
  devtest sample; the greedy-vs-beam gain is also reported per sentence with a paired bootstrap
  confidence interval (fixed seed), because 50 sentences per pair is a noisy sample.
- Sample: 50 evenly spaced devtest sentences (`sample_indices`), the same for every pair, 12
  directed pairs, greedy vs 5 beams. Greedy is also run on all 1012 sentences for the 4 app
  directions, to give the token-ratio and guard checks more than 50 samples. The FLORES archive is
  pinned by SHA-256 (trust on first use) and kept in gitignored `eval/data/` (CC BY-SA 4.0).
- `IndicTrans2Translator.translate_with_stats` returns the text plus token counts and whether the
  cap was hit; `translate()` is a thin wrapper that still raises on a cap hit. Added so the eval
  can record a runaway and keep going instead of catching an exception.
- Power: every timed run reads the Windows power state, refuses to start off AC (`--allow-battery`
  runs but tags results as battery), aborts if the state changes mid-run, and never accepts
  "unknown". The translation script waits up to 8 h for AC and redoes a shard it started on a
  changed state. Battery and AC numbers are never pooled.
- Gnani budget: `plan` 132 expected calls (40 TTS, 41 turns x 2 = 82, 10 real STT) against a hard
  cap of 155 kept in a ledger file (`eval/state/`, gitignored) across runs. Every HTTP call is
  counted, retries included. Pacing is a sliding window of at most 3 calls per 10 s (Gnani allows
  about 4); a turn reserves both its calls up front, outside the timed region, so waiting never
  inflates latency. A first plan of one turn per 6 s was wrong (4 calls inside 10 s) and was
  replaced by the window. A 429 is retried 3 times with 10/20/30 s backoff; a retried turn is
  excluded from the latency sample and the retry count is reported.
- The first of the 41 turns is a warm-up and is discarded, so the latency sample is 40 turns. With
  n=40 the p95 is close to the maximum, so n is printed beside it.
- TTS-to-STT audio is Gnani's voice into Gnani's ears: clean, an optimistic best case. It is
  labeled "clean synthetic audio" everywhere. The real-speech set (10 clips, the author's own
  voice) is every 4th of those 40 sentences, so each recording has a synthetic twin. TTS output
  (24 kHz) is resampled to 16 kHz with `audioop.ratecv` (Python 3.12 only; it is removed in 3.13)
  to match what the browser uploads.
- STT text is normalized (NFC, punctuation to space, whitespace collapsed, case folded) before CER,
  chrF++ and word matching. Start-of-clip analysis aligns normalized words with difflib and
  compares the miss rate of the first 2 words with the rest.
- Not added: a `sounddevice` recording script (a new dependency that was not approved). Recording
  instructions use Audacity instead (docs/EVAL.md).

## Direction change: delivery directions (2026-10-12)
- Why: generic interpreters (Google conversation mode, Bhashini, Samsung) exist; the gap is a
  customer giving code-mixed directions to a rider in traffic. Product, scope, evaluation and
  slice plan are in DESIGN.md; this records the choices made at approval.
- Approved: landmark names via IndicTrans2 on the span alone, class-label-only fallback, no
  IndicXlit; rider has quick replies only (no free speech); no public tunnel, demo is a recorded
  LAN video; RNNoise and the local-LLM comparison are out.
- Any-to-any over the 10 languages Gnani supports for both STT and TTS. Odia is in neither (docs
  checked 2026-10-11). Tiers: kn en hi bn core, gu ml mr pa ta te beta (te was "reviewed" until 2026-11-01; no speaker had checked it).
- Fact extraction: universal layer (digits, English direction words) for all languages, native
  rules for the verified core only.
- Quick replies: English source, offline machine translation, static table, per-language review
  status. Audio generated on first use and cached on disk (fixed phrases, no personal data,
  gitignored).
- Gnani call cap raised from 155 to 290 for the new evaluation (breakdown in DESIGN.md 11). The
  old FLORES-based Gnani plan in `eval_turns.py` is replaced in slice 6; until then it still runs.
- Day-one probe (`scripts/probe_codemix.py`, 22 calls, probe cap 26): records how Gnani writes
  numbers and English words in Kannada and English transcripts. It uses synthetic TTS audio, so it
  shows the form of transcripts, not recognition accuracy on real code-mixed speech.

## Probe findings: how Gnani writes numbers (2026-10-12, 22 calls, synthetic audio)
- kn-IN STT output is all Kannada script: NO digits and NO Latin. Numbers are Kannada words
  (ಎರಡು, ಮೂರನೇ, ಮುನ್ನೂರ ನಾಲ್ಕು = 304); a split ordinal appears ("ಎರಡು ನೇ"); 14 came out as
  digit-by-digit words ("ಒಂದು ನಾಲ್ಕು"); English words are transliterated (ಗೇಟ್ ನಂಬರ್, ಕ್ರಾಸ್,
  ಮೇನ್, ಆಪೋಸಿಟ್, ಥರ್ಡ್ ಫ್ಲೋರ್, ಫೈವ್ ಬಿ) with spelling variants (ಫ್ಲ್ಯಾಟ್ / ಫ್ಲಾಟ್).
- en-IN on Kannada speech is worse: romanized Kannada, a wrong number ("gate number edu"), one
  empty transcript, one cut-off. Decision: use the speaker's own language code only; no second pass.
- en-IN English output mixes forms: "2nd cross 3rd main" (digits) but "gate number two" (word),
  and "fourth floor" came out as "1/4 floor" (a text-normalization error that turns a floor
  into a fraction).
- Consequence for the extractor: the digit-based universal layer is not enough for Indic output.
  Needed: (1) a number parser per core language (cardinals, ordinals incl. split "ನೇ", hundreds,
  digit-by-digit sequences) normalizing to Arabic digits; (2) trigger lexicons that include the
  native-script transliterations of English words, with spelling variants, normalized for
  ZWJ/virama differences; (3) a rule that reads "1/N floor" as floor N, flagged low confidence;
  (4) ambiguous values (14 vs "1 4") flagged so the chip shows what was heard. Beta languages
  without native rules get only what survives as digits or Latin text, which is a stated limit.
- Caveat: the audio is Gnani TTS, which itself reads "2nd" as "ಎರಡು ನೇ"; real speech will differ.
  The consented Kannada clips are the real test.

## Slice 1: fact extraction (text only)
- Structure: `saathi.facts` = tokenizer with original offsets (spans index the input), a `key()`
  normalizer (NFC, casefold, ZWJ/ZWNJ removed, nukta dropped, chandrabindu to anusvara, all Unicode
  digits to ASCII, trailing virama stripped) applied to transcripts and lexicon entries alike, a
  `Lexicon` dataclass per language, and number grammar in `numbers.py`. Language support is data
  (`lexicons.py`); the English layer is merged under kn, hi and bn. Other table languages get only
  the English/digit layer (stated limit).
- Rules come from the probe: no digits in kn output so Kannada number words incl. split ordinal
  "ನೇ" and tens sandhi; transliterated trigger words with spelling variants; "1/N floor" is read as
  floor N with confidence "low".
- Ambiguity: a run of two or more single digits ("ಒಂದು ನಾಲ್ಕು", "1 4") is never merged. `value` is
  the words as heard, `reading` the candidate ("14"), `ambiguous=True`, so the chip shows what was heard.
- Precision first: triggers combine with a value after or before (optionally through "number").
  Candidates are resolved by priority (explicit/trigger-first, then bare value-first, then bare
  value-after) and claim token ranges, so one value never feeds two facts. Range caps: gate, cross,
  main, block 99; floor 60; flat 9999 (larger is STT noise, not extracted).
- Landmarks: prefix trigger ("opposite X") or postposition after the name ("X के सामने"), capped at 4
  tokens, stopping at punctuation, claimed values, stopwords and other landmark words. Postposition
  landmarks are open-ended, so they are "low" confidence. "house" maps to the flat kind.
- Scoring (`evaluation/factscore.py`, `scripts/score_facts.py`): exact match on kind and normalized
  value. Ambiguous predictions are not asserted: excluded from precision, counted as a recall
  miss, reported separately with whether the candidate reading matched.
- Gold set `eval/gold/directions.json`: 30 synthetic utterances (12 en, 10 kn, 4 hi, 4 bn). Split
  rule: dev iff the number in the id is divisible by 3 (10 dev, 20 test). The test split is frozen by
  a SHA-256 pinned in `tests/test_fact_gold.py`; `--errors` is refused on test. Rules were tuned on
  dev only; test was scored once.
- Results (text only): dev precision 1.00, recall 0.94; test precision 1.00, recall 0.96 (3 misses:
  unsupported "ground floor", two ambiguous digit-by-digit flats). Caveat: the author wrote both the
  gold texts (in the probe's observed forms, not real STT output) and the lexicons, so these are
  optimistic and partly circular. Real accuracy needs the consented clips.
- Limits: no "ground floor"; Hindi and Bengali numbers cover roughly up to 50 plus tens and hundreds;
  native lexicons are not validated against real speaker STT.

## Slice 2: room backend
- Code: `rooms.py` (state, no HTTP) and `room_routes.py` (router built by `create_app`, managers and
  fakes injected). The old `POST /turn` is untouched; the UI of slice 3 moves to room turns.
- Room code: 6 symbols from a 31-symbol alphabet without I L O 0 1 (about 29.7 bits). Path format is
  validated; guessing is limited by a per-IP limiter on create and join (`ROOM_RATE_LIMIT_PER_MINUTE`,
  default 10) that counts every attempt, hit or miss, plus 50 rooms at most (`MAX_ROOMS`).
- Tokens: `secrets.token_urlsafe(16)` (128 bits), one per slot, sent as `Authorization: Bearer`. Not in
  the URL, because uvicorn logs URLs. Consequence: browser `EventSource` cannot set headers, so the
  slice 3 UI reads the SSE stream with `fetch` and a stream reader.
- Authorization fails closed with one answer: unknown room, expired room, wrong token and another
  room's token all return the same 404 `room not found`, so codes cannot be probed. Tokens are compared
  with `hmac.compare_digest`. Role rules after that: only the customer sends turns (403 otherwise),
  only the rider sends quick replies. Audio is served only inside its own room and only by id.
- Slots: the creator is the customer, the joiner is the rider; the same language on both sides is
  refused (nothing to interpret). The language pair comes from the room, never from the client.
- TTL: 30 min idle (touched by join, turn, quick reply; SSE keepalives do not count), 2 h hard.
  Expiry is lazy (checked on access and on create) with no background task; the room cap bounds memory.
- Events: one queue per role (32 slots, oldest dropped when a reader stalls). A new SSE connection
  replaces the old one for that role, which suits a phone that reconnects. Each stream starts with a
  `state` snapshot (so a join that happened before connecting is not missed). Events for a role with
  no open stream are dropped, not replayed; turns are not retried. `closed` ends the stream.
- Turn audio: kept in memory 60 s, last 5 per room, fetched at `/rooms/{code}/turns/{id}/audio`. The
  rider's `turn` event carries translation, facts, `verified` and the audio path. The customer's HTTP
  response carries facts and `verified` only: no transcript or translation is returned to anyone
  but the rider, and the unreliable-translation error no longer echoes the transcript.
- `verified`: `run_turn` now returns `facts` (from the source transcript, so chips survive a bad
  translation) and `verified=True` when the runaway guards passed. Real verification (number
  placeholders returning once) arrives with masking in slice 5; until then the flag means "guards passed".
- Quick replies: the endpoint accepts a `phrase_id` from three placeholder ids (`coming_2_min`,
  `reached_gate`, `cannot_find`). Text, translations and audio belong to the quick-reply table.
- Audio upload checks: content type must be a WAV type (415), WAV header and 60 s limit (400), 2.5 MB
  (413) via the existing validator. The size check happens after Starlette has spooled the multipart
  body, so an oversized upload still costs the server the transfer (fine on a LAN, not for the internet).
- Logs carry language codes, fact counts and timings only.

## Slice 3: rider and customer screens
- Pages: `index.html` (role choice), `customer.html`, `rider.html`, each a small ES module (`customer.js`,
  `rider.js`) over shared `room-client.js`, `ui.js`, `audio-player.js`. The old single-phone page moved
  unchanged to `solo.html` (still `main.js`, still `/turn`) so its retry e2e keeps guarding that logic.
- SSE: `fetch` streaming with `Authorization: Bearer`, parsed by the pure `sse.js` (chunk-split, CRLF,
  comments, bad JSON dropped). The stream reconnects after 2 s unless the room is closed or gone (404);
  events missed while disconnected are not replayed (slice 2 behaviour).
- Tokens live in JS memory only (no storage). A page reload leaves the room; the customer ends rooms
  with End room (DELETE). The rider link carries only the code (`rider.html?code=`), never a token.
- Audio: one persistent `<audio>` element. The rider's Join tap (and the customer's Create tap) plays
  50 ms of silence, which lets later turns auto-play. Audio needs the token, so it is fetched with
  fetch into an object URL; only paths under `/rooms/<own code>/turns/` are fetched. Repeat replays
  that object URL: no network call (the e2e counts audio requests).
- Room turns are sent once, with no automatic retry (unlike `/turn`), so a 503 cannot silently pay for
  STT twice. The WAV stays for "Try again" when the error class allows it (`classify` in `retry.js`).
- Chips (`chips.js`) come from `facts`, ordered gate, floor, cross, main, block, flat, landmark; an
  ambiguous fact shows the words heard plus "could be 14"; low confidence gets a dashed border and
  "check this". English labels only; localized labels were not done (cut first, per plan).
- Language picker: `GET /languages` (new, public, read-only) from `languages.py`; labels add
  "(beta)" for the beta tier, none for the core (te carried "(reviewed)" until 2026-11-01).
- Quick replies (contract change, strictly needed): the rider's POST must reach the customer as words
  and audio, so the table now exists. `quickreplies.py` holds 3 phrases for en (source), hi, bn, kn
  (machine output supplied by the author, `review_status: "pending"`, shown to the customer as
  "Unreviewed machine translation"). `GET /quick-replies` serves the table. Ids changed:
  `cannot_find` became `which_floor` (the third phrase is "Which floor?"); `reached_gate` and
  `coming_2_min` are unchanged. The quick-reply event now carries `phrase_id`, `text`, `review_status`
  and `audio_path` (null if TTS failed; the text is still delivered). Text is chosen by the customer's
  language on the server; if the customer's language has no phrases the POST returns 400 and the rider
  UI disables the buttons with a reason. The rider sees labels in their own language when the table has
  it, else English. Audio is synthesized on first use per (language, phrase), cached in memory for the
  process (fixed phrases hold no personal data; no disk cache yet), and served through the existing
  turn-audio route. First use of each phrase therefore costs one Gnani TTS call.
- E2E: `tests/e2e/serve.py` now injects a fake Gnani and a fake translator (the translator returns
  markup to prove text-only rendering). `rooms.spec.js` uses two browser contexts, Chromium's fake
  microphone, and fails on any console error or warning.
- Not verified: real phones, iOS audio unlock, real Gnani audio in the new screens.

## Slice 4: TTS loudness and integration (offline part)
- Where: `GnaniClient.synthesize` is the one place TTS audio is produced (turns and quick replies),
  so `loudness.normalize_or_passthrough` runs there, after the streaming-WAV repair, in a worker thread.
- Algorithm (`loudness.py`): RMS level to -18 dBFS, then a smoothed look-around peak limiter with a
  -1 dBFS ceiling (required gain min-filtered then box-averaged over 5 ms, so the ceiling holds without
  clicks). Gain is capped at +30 dB. Clips below -70 dBFS RMS are treated as silence and returned as is.
  RMS, not LUFS: no K-weighting needed for short single-voice clips; simpler and testable.
- Formats: 16-bit PCM, any rate, mono or multichannel (levelled together). Anything else raises
  `AudioError` in `normalize_wav`.
- Failure policy: passthrough. Quiet audio beats no audio, and Gnani was already asked for 16-bit
  mono, so a rejection is logged as a warning (reason only) and the original WAV is served.
- Dependency: numpy is imported but not declared; it is a hard dependency of transformers and
  sacrebleu (both pinned). Declare it in pyproject if those ever change.
- Integration: `tests/test_integration.py` runs customer WAV -> real `GnaniClient` (respx) -> facts ->
  fake translator -> rider event -> audio fetch, and checks the served level. No gaps found; the
  e2e suite uses a fake Gnani, so it does not cover normalization.
- Not verified: how the normalized audio sounds on real Gnani output and phone speakers; the LAN check
  (`docs/LAN_CHECK.md`) is prepared, not run.

## Priority 2 / noise eval (offline part)
- Harness: `scripts/eval_noise.py` (`run [--dry-run]`, `report`) over `src/saathi/evaluation/noisemix.py`
  and `noiseeval.py`. It supersedes `scripts/eval_turns.py` (FLORES-based, old 155-call plan).
  Author approved 2026-10-29: `eval_turns.py`, `PLANNED_CALLS`, `planned_total` and the old clip
  counts are deleted; `evaluation/turns.py` (`measure_turn`) stays for the latency study, which
  needs a new script when it is planned.
- numpy is declared (`numpy==2.5.3`, the version already in uv.lock) because `loudness.py` and
  `noisemix.py` import it directly.
- Plan: 30 gold utterances x 4 conditions = 120 STT calls, ledger label `noise-stt`. Dry run prints
  every call, flags missing recordings, and fails (exit 2) if spent + planned passes the cap. A real
  run refuses unless every recording exists, passes `check_recording` and every mix succeeds, so no
  call is paid for before the inputs are known good. Results are saved after each call and a
  rerun skips finished clips (a crash or a 429 stop does not waste paid calls).
- Recordings: `eval/audio/gold/<gold id>.wav`, 16 kHz mono 16-bit (gitignored). Wrong rate is
  refused, never resampled, so the mixer cannot silently change what Gnani hears.
- SNR = speech-active RMS / whole-clip noise RMS. Activity detector: 20 ms frames, active when frame
  RMS is within 20 dB of the 95th-percentile frame RMS and above -60 dBFS. Settings are logged per
  mix and stored in the results meta. Noise RMS is over the whole clip because noise does not pause.
- Noise: a seeded window of a local WAV, or seeded 1/f pink noise (default; no downloads). Synthetic
  pink noise is a controlled stressor, not street audio: the write-up must not call it traffic.
  Per-clip seed = sha256(seed, utterance id, condition), so output is byte-identical for a seed.
- Peak handling: if speech plus noise passes 0.99 full scale the whole mix is scaled down, never
  clipped; SNR is unchanged. The clean condition sends the recording byte for byte.
- Scoring reuses `factscore` (`score_transcript`): STT transcript -> `extract_facts` -> same
  precision/recall rules as the text-only gold scores (ambiguous readings count as a miss).
  Bootstrap: 2000 resamples of utterances, seed fixed, percentile 95% CI; the same resampled
  indices are used for every condition so "recall drop vs clean" is a paired interval. Only
  utterances present in all four conditions are used. Test (20) and dev (10) are reported separately;
  the headline is test. With about 20 utterances the intervals are wide.

## Priority 2 / noise eval: recorded street noise primary (2026-10-29)
- Conditions are now clean, `street_20`, `street_10`, `street_5` (primary) and `pink_10` (secondary):
  150 planned STT calls, ledger 22 spent + 150 = 172 of cap 290, headroom 118 for 429 retries.
  Replaces the earlier `snr20/10/5` pink-only plan (no results had been produced under those names).
- Why: seeded pink noise is repeatable but is not traffic; a recording of real street noise is the
  claim worth making. Pink stays as one 10 dB stressor so there is a controlled reference.
- Street bed: `eval/audio/noise/street.wav` (`--street-file`), 16 kHz mono 16-bit, at least 30 s and at
  least as long as the longest utterance; `eval/audio/` is already gitignored. No upper limit (the
  60 s cap is for speech). Each clip uses a random window chosen by the per-clip seed. A missing or
  invalid file is one problem line; dry-run prints `Street noise: ... [MISSING]` and a real run
  refuses before any call. Pink clips are still prepared without it.
- The report prints street and pink as separate tables, each against clean. They are never pooled:
  different noise, different claim. `convert_recording.py --street` makes the bed from a phone
  recording (ffmpeg, argument list, output validated by `check_recording` with bounds 30 s and no
  maximum; written via a temp file so a failed conversion never replaces an existing file).
- Whatever the bed contains is whatever the author recorded: the write-up should describe it
  (place, time, phone) and not call it representative of all Indian streets.

## Quick replies reviewed; slice 5 priorities (2026-10-29)

- bn and hi quick replies were corrected by the author and are marked `reviewed`; kn stays
  `pending` until a friend checks it. hi "coming in 2 minutes" is "बस 2 मिनट" because "आ रहा हूँ"
  is gendered and the rider's gender is unknown.
- Loanwords used as-is in Indian addresses (cross, main, gate, floor, opposite, block, flat) must
  stay as transliterated loanwords in the target script. The live kn->bn turn mistranslated
  "opposite" and "main", so this is the top item of slice 5 (masking).
- Landmark chips must render in the rider's language, not the speaker's script (a Bengali rider
  could not read the Kannada landmark). Second top item of slice 5.

## Roles are independent of languages; two-way turns and per-role quick replies (2026-10-29)

- Product rule: the customer and the rider can each use any of the 10 languages, in both
  directions. No code, default, fixture or doc may tie a role to a language. Language pairs in
  tests, demos and the eval live-turn fixture (`evaluation/liveturn.py`, kn to bn) are examples
  only. Both screens offer all 10 languages with no preselected choice
  (placeholder option; buttons stay disabled until chosen). The solo page has two pickers with the
  same rule.
- Either role may POST a turn. The source language is the speaker's, the target is the other
  participant's, and the `turn` event goes to the other role only; the sender gets the response and
  shows chips of what they said. Fact extraction already depends only on the spoken language, so
  the universal layer (all 10) and the native rules (kn en hi bn) apply to riders exactly as to
  customers. Landmark rendering in the listener's language is still slice 5, not done here.
- The rider's talk button is deliberately secondary ("use when stopped") and sits below the quick
  replies: riding is the case the product is designed around.
- Quick replies: three ids per sender role. Rider: `reached_gate`, `which_floor`, `coming_2_min`.
  Customer: `come_to_gate`, `coming_down`, `leave_at_security`. An id from the other role is
  rejected (422). The phrase is sent in the RECIPIENT's language. All 10 languages are covered.
- `come_to_gate` is "Come to the gate" with no number. A fixed, pre-translated phrase cannot carry
  a variable, and splicing a number into machine-translated text would be exactly the unverified
  number handling the product exists to avoid. The customer says the number by voice. This
  deliberately deviates from the brief's "Come to gate number ...".
- Review status is per phrase, not per language: the rider's bn and hi phrases the author corrected
  stay `reviewed` (texts unchanged); en is the source; everything else is `pending`, including the
  new customer bn and hi phrases and the rider's kn. The UI shows the "unreviewed machine
  translation" note for pending phrases.
- The table was generated once with `scripts/gen_quick_replies.py` (local en-indic model, no
  network) and pasted unedited as data. Known weaknesses of that output, left pending on purpose
  for a speaker to fix: some Tamil phrases look truncated or subjectless; Punjabi uses a decomposed
  nukta and an ASCII apostrophe; Hindi "I'm coming down" is gendered; Telugu rider phrases use a
  third-person verb; Marathi "gate" is an odd word; several phrases end in a danda or full stop.

## Slice 5: masking, listener-language landmarks, hi/bn numbers, latency tooling (2026-10-29)
- Toolkit finding: IndicProcessor only protects emails, URLs, multi-part numerals and
  `[A-Za-z0-9]*[#|@]\w+` tokens. Bare digits and words like "cross" are not protected, so the
  default path mistranslates them.
- Placeholder choice: `#L{n}`, numbered from 51. Probe on the dev split (30 sentences, real model),
  placeholder survived translation: `#L{n}` 29/30, `<{n}>` 24/30, `XQ{n}Z` 22/30, `<ID{n}>` 12/30,
  `[ID{n}]` 10/30, `ID{n}` 6/30 (eval/results/placeholder_probe.json). Numbering from 51 keeps
  the slots clear of small numbers the model might invent.
- `verified` means every slot came back exactly once and no unknown placeholder appeared. Fallback
  chain: verified masked text, then the fact summary in the listener's language, then the plain
  unmasked translation with verified False. The summary uses only extracted facts and the table.
- Digits are plain 0-9 in every language (author decision, 2026-10-29). `restore` also rewrites any
  native digit the model wrote itself, so chips, summaries and spoken text never mix numerals; the
  bn quick reply "coming in 2 minutes" now reads "2 মিনিটে আসছি" (still reviewed).
- Loanword spellings (src/saathi/loanwords.py) are hand-written and unreviewed. Beta languages are
  the likeliest to be wrong. Language support stays data in one table, never per-language branches.
- `Fact` gained `value_start`, `value_end` (spans for masking) and `local` (listener-language
  name). `FactOut` exposes `local`. The speaker still sees what was said. Superseded 2026-10-29
  (author decision): the listener chip shows `local` followed by the original in brackets, for
  example "गणेश मंदिर (ಗಣೇಶ ದೇವಸ್ಥಾನ)", because street signs are in the local script, and a note says
  the landmark is machine-translated. With no usable `local` (missing, empty, rejected by
  `plausible`, or equal to the original) the chip shows the original alone, not an empty chip.
  Numeric chips never change. A Hindi rider can no longer read the original, but can match it.
- Quick replies 2026-10-29: the kn rider phrase now says "gate" with the loanword ಗೇಟ್ as Gnani
  STT spells it (was "door"). All 10 languages were back-translated with local indic-en
  (scripts/backtranslate_quick_replies.py flags phrases whose key word is lost); pending phrases
  that said "door" or were third person ("it comes") were reworded, all still pending. The hi and
  bn phrases are author-reviewed and were not touched (bn "leave at security" back-translates as
  "safety", a machine artefact of the loanword).
- Landmark localization translates the span alone (masked) and accepts it only if verified and
  `plausible` (non-empty, no "#", no repeated phrase, bounded length, at least 80% target script).
  `plausible` catches runaway output, not wrong-but-fluent output; the author should eyeball it.
- hi and bn: numbers 51-99 added, hi flat trigger (फ्लैट, फ्लेट, मकान), bn digit-ordinal
  suffixes. Not validated against real STT. "বাড়ি/বাসা" skipped on purpose (too ambiguous).
  The gold test split stays frozen; nothing was tuned on it.
- Latency study: 20 measured turns x 2 calls = 40 calls; the translator is warmed locally first
  so no model load is timed; audio comes from eval/audio/latency/, so no TTS is spent making it;
  no text is printed or saved. `live_turn.py --target X` makes each beta language one 3-call smoke.
- Text A/B (eval/results/masking_ab.json, 90 gold turns, real models): default recall 0.674,
  masked 0.747, masked + summary 0.843; loanwords kept 128, 153, 166 of 255. Text only: it does
  not cover STT or TTS, and the gold text is ours, not recorded speech. Corrected 2026-10-31: the
  first run (commit 8e2d64d) showed 0.808 and 0.851 and did not reproduce, cause unknown. Masking
  is a modest improvement; the chips and the summary fallback are the safety layer.

## No people in the evaluation or the demo (2026-10-29)
Nobody is recorded. Address-fact audio is Gnani TTS, labelled "clean synthetic"; real human speech
is FLEURS (CC BY 4.0), 10 clips per language. Rejected: friend recordings (consent, scheduling,
and the Kannada set would depend on one voice) and author recordings. Cost: no real-speaker
address result exists, and EVAL.md says so beside every number.

## FLEURS clip selection
First eligible clips in archive order (3 to 30 s, one per sentence id), streamed with early stop so
the 4.8 GB archives are not downloaded. No listening, so no cherry-picking. Pinned by SHA-256 of the
converted 16-bit WAV in a committed manifest (trust on first use, then enforced). FLEURS WAVs are
32-bit float; `float_wav_to_pcm16` converts before pinning so the pin matches what is scored.

## Street noise
One licensed recording ("College Street", Freesound 181026, CC BY 4.0). The public preview is a
lossy mp3 (originals need a login) with distant hawker voices; both limits are stated in EVAL.md.
Pink noise stays a secondary condition.

## Chip labels in the listener's language
`labels.py`: English is the source, bn and hi use the author-reviewed forms, other languages use the
loanword table and are marked "pending" in the UI. Chips themselves still come from the source
transcript, so a wrong label cannot change a value.

## Demo input mode
Behind `SAATHI_DEMO_INPUT` (off by default). The client sends a prepared clip with `X-Demo-Clip: 1`,
honoured only when the flag is on; clips are served only by id from a manifest, so a request cannot
name a path. Both screens show a badge so a clip is never mistaken for live speech. The clips are
generated offline (`make_demo_clips.py`), never at request time.

## Gnani call cap raised to 780 (2026-10-29)
Approved by the author for the FLEURS STT, gold TTS and STT, demo clips and demo takes (breakdown
in DESIGN.md 11: 739 expected plus a 41-call retry reserve). The demo sentences are back-translated
to English with the local indic-en model (`scripts/backtranslate_demo.py`, no Gnani calls) as a
substitute for a native read-through; it checks that the meaning and the numbers survive, not that
the Kannada, Tamil or Telugu is natural.

## Tamil and Telugu number words from real STT output (2026-10-29)
The demo clips ta-gate and te-gate gave no chips: Tamil and Telugu STT write spoken numbers as words,
never digits, and only kn, en, hi and bn had native rules. Instead of writing the words from
knowledge of the scripts, `scripts/probe_numbers.py` ran 16 probe sentences (numbers 1-20 as
cardinals and ordinals, the six trigger words, four landmark cues) through Gnani TTS then STT, and
`lexicons_ta_te.py` holds only spellings the STT wrote, including its variants (Tamil floor written
four ways, Telugu నంబర్ and నెంబర్, పందొమ్మిది for the spoken పంతొమ్మిది). Every entry is labelled
"machine-verified, not native-reviewed"; the evidence per entry is in docs/LEXICON_EVIDENCE.md.
Known gaps: numbers above 20, letters, noisy-speech coverage. Tamil ordinal 5 was dropped by the
STT in the full probe and added after a 2-call recheck in which the STT wrote it.
A first probe run lost its transcripts to a timeout after 22 good calls; the probe now saves after
each sentence, resumes, and retries one transport error once after 5 s, counted against its cap.
The same job is needed for gu, ml, mr and pa before they produce chips.

## CI without torch (features branch)

GitHub Actions (`.github/workflows/ci.yml`) must not install torch: the locked torch build is the
CUDA 12.8 wheel plus about 15 nvidia-* packages and triton, several GB for a job that never runs a
model. Choices:
- `uv sync --locked` with `--no-install-package` for torch, triton and every nvidia-* package.
  The small packages (transformers, IndicTransToolkit, sentencepiece) stay, because the code
  imports them at module level. `uv.lock` is unchanged; the exclusion lives in the workflow only.
- A `torch` pytest marker on the six tests in `tests/test_translate.py` whose fake tokenizer/model
  imports torch. CI runs `pytest -m "not model and not torch"`; locally the default run still
  includes them. The `model` marker still covers the real-weights tests.
- mypy: `torch` and `torch.*` were added to the existing `ignore_missing_imports` override for
  untyped packages (the narrowest workaround; no stub package). With torch installed it is
  type-checked as before. One consequence: `scripts/measure_vram.py` returned an `Any`, fixed with
  an explicit `float()`.
- Actions are pinned to commit SHAs with the tag in a comment, `permissions: contents: read`,
  no secrets, and no Gnani key, so CI cannot spend credits.
- Playwright e2e is not in CI yet; it needs browsers and the server, and is run locally.
Verified locally in a scratch env built with the same exclusion (ruff, mypy and 578 tests pass).
The Linux run on GitHub is the final proof and needs a push.

## Per-stage latency in rooms (features branch)

`POST /rooms/{code}/turn` now returns `timings` (stt, translate, tts, total in ms, the numbers
`run_turn` already measured and logged). The speaker's screen shows them under what they sent; the
listener's `turn` event does not carry them, since they are the speaker's wait and the listener
gains nothing from them. Numbers only: no language, text or identifier. `TimingsOut` moved from
`app.py` to `room_routes.py` so solo and room turns share one model. The solo screen's
"stop tap to playback" row stays solo-only (it needs client-side playback timing).

## Please-repeat prompt (features branch)

`POST /rooms/{code}/turn` returns `repeat` (reason, text, review_status) or null. Reasons: `no_facts`
(verified turn, no gate/floor/cross-main/landmark found) and `unverified` (placeholder check failed;
wins when both apply, since the listener got the fallback). The text is in the SPEAKER's language,
shown on their screen only; the listener's event never carries it. It never blocks sending, so a
turn with no facts (for example "okay, thank you") only costs the speaker a line they can ignore.
No Gnani call and no audio: fixed text from `repeatprompts.py`, 2 phrases x 10 languages.
English is the source; the other nine are unreviewed machine output from
`scripts/gen_repeat_prompts.py` (local IndicTrans2), all "pending" and labelled so on screen.
The first English draft named "gate" and "floor"; the model rendered them as "door" and "ground",
and "say them again" came out as "tell them" (a person) in five languages. The shipped English
avoids both ("No address details were found. Please repeat the address."). Known stiff outputs
for review: bn "punorabritti", mr "patta punha kara".
Correction: `no_facts` applies to customer turns only. A rider's "coming in 2 minutes" has no address
to find, so a rider turn with no facts gives `repeat: null`. `unverified` applies to both roles.
Review: the author rewrote and approved all four bn and hi prompts (both reasons); they are
"reviewed". The other eight languages stay "pending".

## Pinned delivery card (features branch)

Each room keeps a `Card` (`src/saathi/card.py`): the latest `Fact` per kind plus `previous`, the
value it replaced. Why server-side: a reconnecting phone gets the card from the `state` snapshot,
and both roles see the same thing without the client keeping history. Why that is acceptable for
privacy: it is address data, but it lives only in the room's memory, is wiped by `close()` (also
on TTL expiry), and is never logged or written to disk (a test asserts the transcript does not
reach the logs). Only customer turns update it: a rider has no address to give, and a rider's
"coming in 2 minutes" must not overwrite a gate number. Rider facts still show as chips for that
turn. A turn with no facts changes nothing, so "okay, thank you" cannot erase or un-mark anything.
Within one turn the last fact of a kind wins (a spoken correction comes after the mistake).
"Changed" means the latest update with facts replaced the value; the next such update clears every
marker. The same value repeated is not a change. Only one previous value is kept, not a history.
Delivery: a `card` event to both roles after a customer turn with facts, and `card` inside
`state`; each viewer's copy uses labels in their own language. The marker text ("changed, was 2")
is English UI chrome, like "check this". Known limit: the "was" value of a landmark is shown as
the customer said it, in their script.

## Chip confirm and ask (features branch)

- Confirmation lives on the card entry, in memory, with the card's limits and lifetime.
- The changed marker clears only on the rider's confirm, not on the next customer turn, so a
  correction cannot be missed. A new value resets confirmation and sets the marker again.
- Ask is the chip label plus "?" in the viewer's language; no new phrase table, so it inherits the
  label review status. Asking un-confirms a confirmed chip and keeps the marker.
- Only the rider answers (the card is built from customer turns); the customer gets 403.
- Reply rate limit: quick replies and chip replies share one sliding-window budget of 30 a minute
  per participant (room + role), `REPLY_RATE_LIMIT_PER_MINUTE`. Both push an event to the other
  screen and quick replies can spend a TTS call; neither had a limit. It is per participant, not
  per IP (two phones can share one), and separate from the per-IP turn limiter. Over the limit the
  route returns 429 before doing anything, so no event is sent.

## Reconnect (features branch)

- Rejoin after reload: the session `{code, token, role, language, peer_language}` is kept in
  `sessionStorage` under one key per role (`saathi.session.customer`, `saathi.session.rider`),
  validated strictly on load, and used only by the page whose role matches. Cleared when either
  person ends the room, or when the stream reports the room is closed or gone. (It was one key,
  `saathi.session`, until 2026-11-14; see "Room lifecycle".)
- Token storage reasoning (for the threat model). `sessionStorage`, not `localStorage`: it is per tab
  and is deleted when the tab closes, so a bearer token does not outlive the person's use of the
  room, and a second tab or a later visit never inherits it. The token is a room-scoped bearer
  secret with a 2 hour hard lifetime. Any script on the origin can read web storage, so the real
  protection is that no foreign or inline script can run: that is what the CSP below is for. The URL
  and cookies never carry the token, so there is no CSRF surface and nothing leaks through logs or
  Referer. Residual risk: an XSS would expose the token; mitigated by textContent-only rendering and
  the CSP, not eliminated. An earlier phone left on a shared device is covered by the tab-scoped
  lifetime. Storage can be missing or throw (private windows); every access is guarded and the
  page then simply opens on the create/join screen.
- Catch-up: the server keeps the latest incoming turn and the latest incoming quick reply per
  recipient on the room (at most four entries), in memory, with the card's limits and lifetime. They
  are stored when published even if nobody is subscribed, ride in the `state` snapshot
  (`last_turn`, `last_reply`), are wiped on close or expiry and are never logged. The client shows
  them as "Last message" and loads the audio for Repeat but never plays it; audio lives about 60 s
  server-side, so a late catch-up legitimately has chips and text but no audio. A snapshot
  after a plain network blip is ignored for a turn or reply already on screen. After a reload there
  is no tap, so audio stays locked until the person taps Repeat.
- The event stream stops retrying on 404 (the server answers every bad code, token and expired room
  with the same 404) and on the `closed` event, then clears the session and leaves the room with a
  one-shot message ("The room has ended." / "The room has expired."); where it lands is described
  in "Room lifecycle".
- Retry schedule: 1, 2, 4, 8 s doubling, capped at 15 s, plus up to 30 percent random so phones that
  lost the network together do not return in lockstep. The attempt counter resets once a
  connection is accepted. Time and randomness are injected, so the tests use no real sleeps. A
  visible "Reconnecting..." line shows while the stream is down and clears when it reopens.
- Content-Security-Policy on every response, a pure ASGI middleware (not BaseHTTPMiddleware, so
  SSE is not wrapped): `default-src 'self'; script-src 'self'; object-src 'none'; base-uri 'none';
  frame-ancestors 'none'; media-src 'self' blob:`. No `unsafe-inline` anywhere, scripts or styles.
  Three things had to change rather than loosen the policy: demo.html's inline `<style>` moved to
  `demo.css`, and the `data:,` favicon (blocked by `img-src` falling back to `default-src`) became a
  real `favicon.svg`. Two deliberate deviations: `media-src` adds `blob:` because turn audio is
  fetched with the bearer header and played from an object URL (an `<audio src>` cannot send the
  header), which allows media only, not code; and `frame-ancestors` is `'self'` when demo input is
  on, because /demo.html frames the customer and rider pages. The FastAPI `/docs` Swagger page
  loads a CDN script and inline code, so it does not render under this policy; the API is not
  meant to be browsed.

## Rehearsal 1 fixes (live, kn customer to hi rider)

- Gnani retry: `GnaniClient._post` retries once, after a 1 s wait, on a timeout or a 5xx. Not on
  429 (the rate-limit path has its own handling and a retry would spend the window), not on other
  4xx (the request is wrong, a retry will not help). Only the status code is logged, never
  Gnani's response body, which can echo the transcript. Worst case is two attempts per call, so
  the rate limiter is charged once per call, not per attempt.
- When STT or TTS still fails, the turn route returns 502 with `code: speech_unavailable` and a
  message in the speaker's language (`unavailable.py`, one table). All but English are machine
  translations marked "pending". The legacy `/turn` route keeps its generic message; it is not the
  room flow.
- Opt-in TTS warm-up: `SAATHI_WARM_TTS=1` makes one short English TTS call at startup (the first
  call after idle took 15.9 s live, later ones 1.2 to 5.3 s). Off by default because it spends one
  Gnani call per start; a failure is logged and never stops startup. It warms TTS only, not STT, so
  the demo script still does a throwaway turn.
- Customer turns no longer show per-turn chips on either screen. The pinned delivery card is the
  single place the facts appear; the translated sentence stays. Rider turns keep their chips because
  the card is only updated by customer turns. This also drops the per-turn "landmark machine
  translated" note with those chips; the card chip keeps its own.
- The old landmark in "changed, was X" is shown translated like the current one. `previous_local`
  is copied from the replaced fact (translated when that turn ran), so there is no extra
  translation call and the same fallback rules apply (missing, empty or identical: original only).
- The demo-clip control is hidden when `/demo/clips` has no clip for the language; the demo banner
  stays. The customer's "Nothing received yet." placeholder is hidden once any turn or reply has
  arrived.
- Ask button (finding 1): the cause of "tap changed nothing" was not reproduced with real taps. A
  chip re-render replaced every chip node on each card update, and a node removed between
  touchstart and touchend gets no click, so `renderChips` now keeps unchanged chips. The new
  e2e test fails without that change. This is a defensive fix for the most likely cause, not a
  proven one; the earlier e2e passed because it clicked via a handle looked up after the re-render.
- Demo: a `kn-gate-correction` clip ("Sorry, gate 2") makes only the gate change after
  `kn-bakery`. Clips are prepared, not generated; a full regeneration is 5 calls.

## Overnight batch (features branch)

- `GET /healthz` is liveness only: fixed body, no auth, no dependency call. A probe must not spend
  Gnani credits or fail because an upstream is down. No `/metrics`: nothing consumes it yet.
- Failure-injection tests (`tests/test_failure_injection.py`) assert the room is untouched after
  any failed turn (card, catch-up, stored audio, both event queues). They found one gap: a
  translator exception is a generic 500, not the localized 502 that Gnani failures get. The test
  documents that behaviour; it was not changed because the batch froze behaviour before the
  rehearsal.
- Load test (`scripts/load_rooms.py`): in-process ASGI transport, fake Gnani with a fixed delay,
  identity translator. "Server time" is request wall time minus the fake Gnani wait, so it is
  comparable across delays. Per-IP limits are raised in the script because one IP drives every
  room. Single runs on battery; numbers are rough (see EVAL.md).
- Accessibility (`tests/e2e/a11y.spec.js`): own checks with Playwright only (44 px targets and
  accessible names at 360 px, AA contrast of the token pairs in light and dark). No new
  dependency. The "Back" link in the page header (33x21 px) fails the size check; the look is
  frozen before the rehearsal, so `.sub` is skipped in the size check only, with a comment, and
  the issue was logged at the time.
- Threat model and path-to-production are documents only. The limiter key table never shrinks;
  recorded as an open gap with no mitigation and no test rather than fixed late in a frozen batch.
- The Gnani key test asserts the key is absent from the settings repr and from failure logs.
- The e2e server (`tests/e2e/serve.py`) now runs with very high per-minute limits. All specs share
  one client IP, so adding the a11y spec pushed the suite over the default 10 turns per minute
  and made an unrelated spec fail in full runs (it passed alone). The limits are covered by
  pytest; the one e2e spec about our 429 stubs the response.

## Gnani call cap raised to 900 (2026-10-30)
Approved by the author for the overnight run of 30 Oct: gold TTS (30), noise eval (150), FLEURS
STT (400), latency study (about 40, only on AC power), quick-reply audio (about 30, only if a
script exists) and the gu/ml/mr/pa lexicon probes (at most 64 plus retries), on top of 110 already
spent. Stop rules for a run: 401/402/403 stop at once; 429 backs off and continues; timeout or 5xx
retries once; three consecutive failures stop that run.

## Overnight 30 Oct: evaluation choices

- **Synthetic results are named `*_synth`.** Noise results from TTS speech sit in
  `noise_stt_synth.json` and `noise_summary_synth.md`, so a file name can never be quoted as
  human-speech evidence. FLEURS (real read speech) keeps plain names.
- **Marathi landmarks are limited to two cues.** The STT glues the cue to the name, so for Marathi
  only, "समोर" and "मागे" are also matched as a suffix of the name. Splitting inside tokens for
  every language would add false positives. "Near" and "next to" are not read.
- **Lexicon probe round 2 raised the limit to 72 calls.** Round 1 left four languages without a
  single observed spelling; 70 calls were spent, and the unused two stay in the budget.
- **Held-out set for ta te gu ml mr pa, and the pre-fix score is the one reported.** The pinned
  gold file is untouched. After adding the five spellings the same transcripts score 24/24, which
  is labelled as not held-out, because it is the test set the fixes were tuned on.
- **The old "universal layer only" test was replaced, not weakened.** Its premise (a language with
  no native rules) stopped being true when gu ml mr pa got lexicons.
- **Translation matrix uses recall only, on the "scorable" utterances.** The English extractor also
  reports landmarks, which are open vocabulary and not in the gold, so precision is meaningless.
  A sentence is scorable if its machine-made English text still scores full recall on the
  non-landmark gold facts; otherwise a low cell would blame the translator for a gold mismatch.
  Digits that come back as words count as lost, because the chips show digits.

## Gnani call cap raised to 1500 (2026-10-31)
The Gnani dashboard on 31 Oct showed 92 credits spent across 867 ledger calls (about 0.106 credits
per call) and 4,907 left, so credits are not the constraint; the cap exists to stop a runaway
script, not to ration money. Raised from 900 to 1500 in `evaluation/calls.py`; tests use the
constant. The stop rules (401/402/403 stop, 429 backs off, 5xx retries once, three consecutive
failures stop the run) and the `--dry-run` first rule are unchanged. The measured rate is in
docs/PATH_TO_PRODUCTION.md section 3.

## Phase 5 UI decisions

- Amber, not red, for "changed, was X": a correction is information, not an error.
- Manual interface-text edits live in `chrome_overrides.py` (status per key) and win over the
  generated `chrome_data.py`, so regenerating never destroys a reviewed edit.
- Tiles are a 2-column grid so four facts fit a 360x780 screen without scrolling.
- `label_local` is an optional manifest field; clips without it fall back to English only.
- Customer's "What the rider sees" was removed: it showed nothing the status line did not.
  Echo and incoming blocks are hidden until they have content.
- Demo mode shows timings as one summary line; the per-stage list stays behind a toggle elsewhere.

## Colour and theme

- Light is the default theme (outdoor readability); `theme.js` follows the saved choice, then the
  system setting. A single token block per theme; no per-component dark rules.
- Colour carries meaning twice: the kind hue is never the only cue, each tile also has an icon and
  a text label, so colour-blind riders lose nothing.
- Role colours are tokens (`--customer`, `--rider`); `--accent` resolves per page from `data-role`.
- The theme switch has an English accessible name, so it lives only on the English pages. Room
  pages must not show untranslated words, and a new interface string would mark every language
  as unreviewed again.
- Tiles animate with a translate, not a scale, so tap targets never measure under 44 px mid-animation.

## Conditional masking (2026-11-01)

- Added behind `SAATHI_MASKING_MODE=current|conditional`; the default stays `current` because the
  gold-turn A/B did not show a gain. Result and recommendation are in `docs/EVAL.md`.
- Ordinal words come from the language's own lexicon (first variant), not a new table, so language
  support stays data in one place. Bengali is excluded from ordinal restore because lexicon keys are
  normalised (nukta, ZWJ, trailing virama folded) and are unsafe as display text; bn ordinals stay
  unmasked. A value with no ordinal word is left unmasked instead of guessed.
- Cost accepted: values left unmasked are not checked by the slot verifier.
- English extractor: a full stop after `no`, `nos`, `nr`, `num` joins the value ("Gate No. 2"), and
  `floors`/`storeys` are floor triggers. `scripts/legacy_extractor.py` keeps the old behaviour so
  old and new scores can be shown side by side; evaluation only.
- `make_demo_clips.py --manifest-only` rebuilds the manifest (labels) from clips already on disk,
  so a label change costs no Gnani call.
- The room-line (item 5) shows the demo banner as one ellipsised line with the peer and status lines
  tight below it. A true single line would need a new translated "Demo mode" string, which marks
  every language's interface text unreviewed again; left for the author to decide.

## Level-up pass: look, screens and delivery (2026-11-12)

Aim: a clearer first impression and fewer rough edges at real sizes, without a new identity. The two
role colours, the tile kinds and the rider-first layout stay. Held throughout: no new interface text
(each string needs reviewed translations in ten languages), the Content Security Policy unchanged
(no inline styles or scripts), the contrast tests as the gate for every colour, no Gnani call.

Look
- The headline is said by the two people in the logo's two colours: what the customer does in blue,
  what the rider gets in teal. On a laptop the sample delivery card sits level with it and is as
  tall as the explanation and the role buttons together; on a phone it follows the buttons.
- One filled button at a time. A disabled big button is an outline, not a pale copy of the filled
  one, which read as pressable. The demo link is an outline under the two filled role buttons, with
  the two people's colours as its icon: it is the way in for someone with only one device.
- Confirm and ask under a tile are one two-part bar, so the value stays the loudest thing on the
  tile. Both parts keep the 48 px minimum.
- A tile that a correction changed rings once in amber, and its badge pulses. Like every animation
  here it is off under `prefers-reduced-motion`.
- Split page: each pane header names the language that person picked, in its own script with the
  English name, taken from the existing language list. Inside a frame the title row, colour band and
  Back link are hidden (the heading stays for screen readers; "back" would load the home page into
  half the screen) and the demo banner is a quiet caption instead of a dashed box.
- `--brand` and `--brand-on` were aliases of `--accent` and `--accent-text`. They were removed with
  their one contrast pair; the accent pairs they duplicated are still tested in both themes.
- The home page has a meta description. It is the headline and the pitch word for word, so no new
  copy.

Behaviour found by looking at real sizes
- The pinned microphone sat on top of "Send demo clip" on a 360 px phone and in the split page's
  customer frame at 1366 x 768, so the step after choosing a clip was out of sight. First try: a
  static microphone in demo mode. It broke the tested rule that the microphone is large and inside
  the viewport once the rider has joined, so it was reverted and the test left as it was. Chosen:
  the microphone stays pinned in the thumb zone, and choosing a clip scrolls just enough to bring
  Send clear above it (`revealSend` in `room-screen.js`; the arithmetic is `scrollToClear` in
  `ui.js`, with node tests). It uses `window.scrollBy`, so only the frame's own window moves; a
  screenshot of the split page confirmed the page around the frame stayed put.
- Keyboard focus could land entirely under the pinned microphone: the browser counts a control
  under it as on screen, so Tab left it there (WCAG 2.2 criterion 2.4.11, Focus Not Obscured). The
  customer page now has `scroll-padding-bottom` equal to the room already reserved at the bottom
  of the page (`--mic-room`, one definition for both). That room is an estimate (button height, a
  gap and the home-bar inset: 88 px at 360 px wide), and a two-line microphone label is taller
  (101 px plus its 8 px inset in Kannada at 360 px), so a control can still be partly covered by
  up to about 21 px. The e2e test at 360 x 560 asserts the criterion as written: never entirely
  hidden. Checked in Chromium only; Safari scroll-padding behaviour is not verified.
- A stored replay is a lookup and measures nothing, so the server reports zeros for it on purpose
  (`test_public_app.py` asserts that). The screens showed that as a timing readout of "0.0 s", a
  number nobody took. The client now hides the readout when the total is not positive
  (`wasTimed` in `ui.js`); the server contract is unchanged.

Delivery
- UI files are sent with `Cache-Control: no-cache` (`RevalidatedStaticFiles` in `static_files.py`).
  The pages, scripts and styles keep fixed names and the server sent no cache header, so a browser
  could keep an old script or style by its own rule after a redeploy and pair it with a new page.
  `no-cache` keeps the copy but asks first: an unchanged file costs an empty 304, a changed one is
  sent in full. The header is also set on the 304, and API responses get none
  (`tests/test_static_cache.py`). It does not reach the live site until the next deploy.

Checks, and what they found
- `npm audit`: no vulnerabilities.
- `uv audit`: safe patch updates exist for certifi (2026.7.22 to 2026.10.23), filelock (4.0.10 to
  4.2.10), opentelemetry-api (1.45.0 to 1.45.2) and setuptools (84.0.0 to 84.2.1). Not applied:
  the working environment cannot be re-synced without pulling a CUDA build of torch, and a lock
  change should run the full suite and CI. To apply them: `uv lock --upgrade-package certifi
  --upgrade-package filelock --upgrade-package opentelemetry-api --upgrade-package setuptools`.
  transformers 4.46.3 (44 advisories listed) and torch 2.9.1 (5) are deliberate pins (the
  translation models run pinned remote code); moving them means re-running the evaluation with
  weights, so they are recorded here and not changed.
- Read-only requests to the live site: `/healthz` answers, `/features` reports the guided demo on
  and the single-phone page off, and all 33 UI files match the repository once line endings are
  ignored. The policy headers split as DEPLOY.md says: the content security policy comes from the
  app (tested here), and HSTS, `nosniff`, the referrer policy and the permissions policy come from
  the Caddy configuration (not tested here, only observed on the live site).
- For the author to decide: CI has no dependency audit step. `npm audit` would pass today; a Python
  audit step would fail today on the two pinned packages above, so it needs an allow-list first.
  Dependabot is the other option; confirm its `uv` support against its documentation before
  relying on it.

## Room lifecycle: ending, reloading and going back (2026-11-14)

Aim: leaving a room, reloading it and coming back to it behave the way a finished product's do. No
server change, no new dependency and no new interface text (every message reuses a string that
already exists in ten languages).

Defects found by driving the app, each with a test that failed first
- The split page (`demo.html`) runs a customer frame and a rider frame in one tab, and both wrote
  the one `saathi.session` key, so after a reload the second room had overwritten the first and one
  person was dropped to the start screen. The key is now per role.
- End room reloaded the page at once and sent the delete without waiting for it, so a slow or
  failed request left a room open that the person believed was closed. The page now waits for the
  server's answer (`closeRoom` in `room-client.js`) and only then leaves. If the server cannot be
  reached the person stays in the room, the button comes back and a line says there is no
  connection; a 404 means the room was already gone and is treated as ended.
- Ending a room left the person on the same page with an empty form. A top-level page now goes to the
  home page, replacing its history entry so Back does not return to a dead room, and the home page
  shows the message once. Inside the split page a frame has no home page to show, so it reloads to
  its own start screen with the message there.
- The rider had no way to end a room. Either person can now: the server already let both roles
  delete, and it tells the other side through the stream it closes.
- A rider link for another room (`rider.html?code=...`) was ignored in favour of the room saved in
  the tab. A link with a different code now wins and drops the old session. The old rider slot stays
  taken on the server (the slot is permanent once taken), which is why this is a join of a new room
  and not a rejoin.
- A page restored from the browser's back-forward cache came back exactly as it was left, with a
  dead event stream. A restored page (`pageshow` with `persisted`) now reloads and starts up normally.
- Closing the tab or navigating away while recording, or while a recording is waiting to be sent or
  retried, lost the speech without a word. The browser's leave prompt is armed only in those two
  states and removed once the room ends, so an idle room never nags.

Decisions
- No "Are you sure?" step on End room. It would need a new string in ten languages, and the
  Bengali and Hindi interface text is marked reviewed by the author, so adding words there is not
  mine to do. The cost is that a mistaken tap ends the room for both people and a new room has to be
  made. End room is an outlined button at the bottom of the room, not a filled one.
- The browser's Back button is not intercepted. Taking over Back traps people. The in-room Back link
  stays and leaves without ending the room, so the person can return from the same tab through the
  role button on the home page and the saved session. There is no "return to your room" cue on the
  home page: that is new text and a second source of truth about the room.
- The storage key and the message are not a security boundary change: the token is still in
  `sessionStorage`, never in a URL or cookie, and the legacy `saathi.session` entry is ignored and
  not migrated (a stale token is worth nothing once the room is gone).

Checked in Chromium only. A real back-forward cache restore cannot be reproduced headless, so that
path is tested by dispatching a `pageshow` event with `persisted` set, and the leave prompt by a
cancelable `beforeunload` event; neither was seen in a headed browser.

CI race: a link to another room dropped the old room too late (2026-11-14)
- Symptom: "a rider link for another room wins over the room saved in the tab" failed once in CI on
  main (`#setup` stayed hidden after the last `goto("/rider.html")`) and passed locally and on the PR.
- Cause: a race in the app and in the test together, not a wrong expectation. The rider page dropped
  the saved room only after two requests (`/chrome`, `/languages`) had come back, but the join screen
  is what the page shows by default, so the test's assertions (`#setup` visible, code prefilled, `#room`
  hidden) were already true before start-up ran. The test then left the page before the drop, and the
  next plain visit resumed the old room. Reproduced unthrottled at 2 of 50 on the old code and 30 of 30
  with each start-up request held 150 ms; CPU throttling alone never reproduced it.
- Fix in the app: the saved-room decision (`loadSession` with the link code) now runs before any
  request goes out, so leaving the page at any point after it has already forgotten the old room.
  Fix in the test: the original test and a new one that never lets the language list load both wait
  on the page's own start-up signal (the language list is filled in by the step that chooses between
  the join screen and a saved room) instead of on a state that was true from the first paint.
- Not changed: the customer page loads its saved room late in the same way, but it has no link that
  overrides it, so there is nothing to drop and no equivalent race.
- Harness note: the e2e server keeps the default `MAX_ROOMS` of 50 and a room lives until its idle
  timeout, so `--repeat-each` above about 25 on a test that opens two rooms fails with "Still busy".
  Set `MAX_ROOMS` for such runs; that was not the CI failure.

## Live test with a native Kannada speaker (2026-11-14)

A native Kannada speaker used the live site on 14 November as the customer, with a Bengali rider and
once a Hindi rider, and reported seven problems (F1 to F7 in the README). F1 to F4 were changed, each
with tests that failed first; F5 to F7 are written up and left alone. No server or deploy change, no
new dependency and no new interface text.

What the evidence is, and is not
- Everything here was measured offline on this laptop: the local IndicTrans2 models, the stored gold
  set and the stored demo transcripts. No Gnani call was made (the ledger stays at 1342 of 1500). The
  fixes were not tried on the live site and were not re-tested with the speaker.
- The tester's audio and transcripts were not available. The sentences were rebuilt from the report,
  so the local translator failed in the same way as the live one but did not give the same strings.
  The tester saw 500 and 507; the local run on the old code gave "fifty sixty" and "fifty seven" in
  Bengali. The class of failure is the same, the strings are not.
- The number-word and digit measurements come from `scripts/number_accuracy.py` (local model, no Gnani
  call): `uv run --no-sync python scripts/number_accuracy.py --out after.json`, with `--digits` for the
  digit set. The old-code figures are the same script run with `PYTHONPATH` pointing at a copy of the
  code from commit d0d2162 (`git archive d0d2162 src`, extracted outside the repo), and
  `--compare before.json after.json` prints the difference. The script was first used from a
  gitignored scratch folder and was moved into `scripts/` with no change in behaviour; re-running it
  gave the same 377, 598, 215 and 208 kept, and the same result for every case. The gold-set, demo-set
  and masking A/B figures come from the other committed scripts (`scripts/score_facts.py`,
  `scripts/review_demo_set.py`, `scripts/eval_masking.py`).

F1: a number in the source could be changed or lost without a word
- Reproduction (old code): "ಅಣ್ಣ, ಐವತ್ತಾರು ಅಲ್ಲ, ಐವತ್ತೇಳು ನಂಬರ್ ಡೋರ್ ಗೆ ಬನ್ನಿ" read as 56 and 57 by the number
  reader, but it made no tile (`facts: []`) and nothing was masked, so the turn counted as verified.
  The Bengali output was "আন্ন, পঞ্চাশ ষাট নয়, পঞ্চাশ সাত নম্বর দরজায় আসুন।" and the Hindi output "भाई,
  पचास नहीं, पचास-सात नंबर के दरवाजे पर आएं।"; English was right. Kannada 77 alone came out as
  "সপ্তদশ" (seventeenth) in Bengali and "सत्रह" (17) in Hindi.
- Control: the same sentence with "gate" instead of "door" made a gate tile, and 57 came back exactly,
  but the 56 was still sent as text and came back as "পঞ্চাশ" and "पचास" (50).
- Cause: masking covered only a tile's own value and the loanwords, and `verified` counted only the
  placeholders that had been put in. A number that was not a tile value was neither protected nor
  checked, and with no tile in the sentence nothing was checked at all.
- Rule now: every digit group (up to four digits) and every number word from ten up is locked, that is
  replaced by a placeholder before translation and restored after it, from the parsed value written as
  plain ASCII digits ("05" comes back as "5"). A slot that does not come back exactly once makes the
  turn unverified, which reuses the existing path: the listener gets the tile summary spelled from
  tables (or, with no tile, the plain translation), and the speaker gets the existing "please repeat"
  prompt. Holding numbers out was chosen over translating freely and checking the result: the
  placeholder mechanism and its fallback already exist and were probed
  (`scripts/probe_placeholders.py`), while a check on the translated sentence would need a number
  reader for every listener language, including the odd forms the model writes ("পঞ্চশত সাত"), and
  would still need something to speak when it fails.
- Left to the translator on purpose: number words below ten (they double as ordinary words: Hindi "एक"
  is also "a", Bengali "নয়" is also "is not"); ordinals ("third door" is a position, not a 3); a
  hundred suffix on its own (Bengali "শো" is also "show"); digit runs the grammar calls ambiguous;
  two numbers that touch across a space or one of `. : , - – —` ("2.5", "5:30", "twenty first"),
  because locking half of a figure would put a wrong number in the sentence ("56, 57" with a space
  after the comma is a list and is locked); a number that overlaps a tile value (the tile owns it);
  and digit runs of five or more digits.
- Measured on the local translator, kept meaning the intended number appears in the rider's sentence.
  The cases are 22 values and a hundred, in a minutes, a meters and a door sentence, from kn, hi and bn
  to en, hi, bn and kn (621 cases for words, 216 for digits):

  | | Kept | Silent losses | Flagged unverified |
  |---|---|---|---|
  | Number words, old code | 377 of 621 | 244 | 0 |
  | Number words, now | 598 of 621 | 0 | 23 |
  | Digits, old code | 215 of 216 | 1 | 0 |
  | Digits, now | 208 of 216 | 0 | 8 |

  Compound words (405 cases) went from 174 to 390 kept; single-digit words from 203 to 208 of 216. The
  words below ten were kept 72 of 72 in both the minutes and the meters sentences before and after,
  so leaving them to the translator cost nothing there; in the door sentences they went from 59 to
  64 of 72, and the other 8 are the flagged Kannada-to-Hindi door cases below. After the change no
  wrong or missing number went unflagged in these cases.

The Kannada-to-Hindi door sentences are all flagged (a cost, stated plainly)
- All 31 Kannada-to-Hindi door sentences (8 digit values and 23 word values) come out unverified. The
  masked text is the same for every number ("ಅಣ್ಣ, #L51 ನಂಬರ್ ಡೋರ್ ಗೆ ಬನ್ನಿ"), and the Hindi model
  answers it with "भाई, नंबर 1 पर आएं।", so the placeholder never comes back. The flag is correct, and
  the fallback is the tile summary: "फ्लैट N" carried the right number in 31 of 31 end to end, with none
  wrong. The speaker gets the "please repeat" prompt each time, and the Hindi listener hears a short
  tile, not a sentence.
- On the old code the same sentences gave the right number in 8 of 8 digit cases and 11 of 23 word
  cases, and lost it silently in 12 of 23. So this trades 12 silent losses for 31 flagged turns.
- The Hindi model dropping placeholders is not new. Run on the committed code, "दादा, ঊনষাট নম্বর
  গেটে আসুন" (Bengali to Hindi) came out as "दादा, ऊनबिंश द्वार पर आएं।" with the turn counted as
  verified (the 59 garbled), and the Kannada door sentence as "भाई, दरवाजे पर चलो, पचास नंबर पर" (50
  instead of 57), also verified. The same sentences now hit the check. Only these four sentences were
  run on both versions of the code; the larger figures above compare stored runs.
- When the sentence has no tile the flag does not protect what the listener hears: nothing exists to
  speak in place of the translation, so the listener still hears the plain translation, as before.
  Seen in Bengali to Hindi with the inflected "গেটে", which made no gate tile in these runs (the bare
  "গেট" did): the word-number sentence reached the Hindi rider garbled and the same sentence with "৫৯"
  as "59 वें गेट", and both were flagged.
- What the listener's screen shows for a flagged turn with no tile, checked on 2026-11-15 with the real
  app and pages in Chromium and a stub translator that loses the placeholder and answers the plain
  sentence with a wrong number (no Gnani call, no model):
  - The masked sentence with the lost placeholder ("नंबर 1 ...") is never spoken or shown. Text to
    speech and the screen both get the plain translation, which can carry a wrong number.
  - The listener's screen does show "The translation could not be fully checked; trust the facts
    above." in both directions, and again when the last message is shown after a reload. With no tile
    there are no facts above it: the pinned card is empty, or holds only a landmark, so the advice has
    nothing to point at and does not say which part to doubt.
  - If the browser does not start the audio by itself, that line is replaced by "Tap Repeat to hear
    it.", and Repeat then plays the unchecked sentence with no warning in the status line. The
    translation text, with the wrong number, stays on screen. `rider.js` assumes audio is locked after
    a reload until a tap; headless Chromium still allowed it, so the refusal was reproduced only with
    autoplay emulated strictly (a play() allowed only inside a tap or on an element a tap already
    started). A real phone was not tried.
  - A turn whose only tile is a landmark with no usable local name speaks the plain translation too
    (the summary is empty). With a usable name, only "Landmark <name>" is spoken and the number in the
    sentence is not spoken at all.
  - The single-phone test page (`/turn`) gets neither `verified` nor the tiles, so it shows and speaks
    the same text with no warning. In public mode `/turn` answers 404, so only a local server has it.
  - With the real model the case did not turn up: all 31 flagged turns in the measured set are
    Kannada to Hindi door sentences with a Flat tile, so the listener heard "फ्लैट N" each time (run
    through `translate_transcript`: 31 flagged, 31 with a tile, none without).
- Not done: translating again as plain text and reading the result back for the number. That is a
  separate design with its own failure modes; the choice is the author's (see the end of this section).

F2: door, house and room numbers made no tile
- Before this, English "flat" and "house", Kannada "ಹೌಸ್" and Hindi "मकान" were flat triggers. The
  door and room words in all four languages (ಡೋರ್, दरवाजा, দরজা, "room") and the other house words
  were not. They now make the existing Flat tile, with no new tile type, when a word for "number"
  links them to the value, in both orders: "door number 57" and "57 number door" in English,
  Kannada, Hindi and Bengali, and in Hindi also "57 नंबर के दरवाजे" (a linker word, `flat_linkers`).
- The "number" word is required (`numbered_flat_words`). Alone these are ordinary words ("the third
  door", "open the door"), so a bare value beside one is not a flat. The old triggers keep their old
  behaviour.
- Not covered: "room 304" without "number"; Hindi "मकान का नंबर 57" with the trigger first; the
  other six languages; and a correction after the door word ("door number 56, not 57"), where the
  existing negation rule keeps the first number, which is right in English and wrong in Kannada,
  Hindi and Bengali, where "not" follows the number it cancels.

F3: Bengali 59 (ঊনষাট) came out as 99
- Reader check first: the joined long-vowel form (ঊন, U+098A) was read correctly; the joined
  short-vowel form (উন, U+0989) read nothing from 39 to 89 (29 worked from a table); the split form
  "ঊন ষাট" read as 60. So the parser was partly wrong, and it never returned 99.
- Fix: `one_less_prefixes` in the Bengali lexicon. A one-less prefix with a tens word of 30 or more
  gives the tens minus one. Joined forms read 19 to 89 in both vowel spellings, split forms 29 to 89,
  and after a hundred only the joined form is read ("একশো ঊন ষাট" stays 100 and 59).
- Not explained: the live 99. The reader cannot produce it, and the local translator's plain output
  for ঊনষাট was a garbled word in Hindi, 19 in Kannada and "sixty-nine" in English, which makes a
  mistranslation plausible but is not the live result. Its cause is not established, and the README
  says so. With the number held out, the sentence gave 59 in Kannada and English; the Hindi
  translation was flagged unverified. With a door word, "দাদা, ঊনষাট নম্বর ঘরে আসুন" made a flat 59
  tile and verified in Kannada, Hindi and English.

F4: the speaker was part of a landmark tile
- Cause: the landmark is the run of words before a place word ("near", "के पास"), and "I" and a form of
  address were not stop words. "भैया मैं मंदिर के पास वाले गेट के पास हूँ" gave two tiles, "भैया मैं
  मंदिर" and "वाले गेट"; "আমি মন্দিরের কাছে গেটে আছি" gave "আমি মন্দিরের"; "ಅಣ್ಣ ನಾನು ದೇವಸ್ಥಾನದ ಹತ್ತಿರ
  ಇದ್ದೇನೆ" gave "ಅಣ್ಣ ನಾನು ದೇವಸ್ಥಾನದ". Not every wording split: "भैया मैं मंदिर वाले गेट के पास हूँ" was
  already one tile "मंदिर वाले गेट" on the old code, so only the "के पास वाले" and "के सामने वाले"
  wordings reproduced the split.
- Fix: the speaker and the address words are stop words for Hindi, Bengali and Kannada (`_PERSON_HI`,
  `_PERSON_BN`, `_PERSON_KN` in `facts/lexicons.py`), and in Hindi "X के पास वाले Y" stays one landmark
  (`_linked_noun`, `landmark_linkers`). Now: "मंदिर के पास वाले गेट", "मंदिर के सामने वाले गेट",
  "মন্দিরের" and "ದೇವಸ್ಥಾನದ".
- Costs: a place name that starts with one of these words (a temple called "दादा ...", "ಅಕ್ಕ ...") loses
  that word in the tile, not in the translation. "Sir", "madam" and Latin "main" are not listed. There
  is no join across a comma, the join needs a noun after the linker, and it is Hindi only.
- The translated chips for the joined Hindi tile "मंदिर वाले गेट" read well in Bengali ("মন্দিরের গেট")
  and literally in English ("Temple holders gate") and Kannada. That is the translator's output for the
  tile text and was not changed.

Not changed, as observed
- F5, a landmark cut at four words. Reproduced on the rebuilt letter-by-letter sentence "ಎಚ್ ಎಸ್ ಆರ್ ಬಿ
  ಡಿ ಕಾಂಪ್ಲೆಕ್ಸ್ ಹತ್ತಿರ", which gives the tile "ಆರ್ ಬಿ ಡಿ ಕಾಂಪ್ಲೆಕ್ಸ್"; with an "ಎ" after "ಡಿ" it gives
  "ಬಿ ಡಿ ಎ ಕಾಂಪ್ಲೆಕ್ಸ್". `_MAX_LANDMARK_TOKENS = 4` keeps the four words nearest the place word. The
  tester's exact transcript is not known. Raising the cap changes every landmark tile, so it needs
  acronym cases in the gold set first.
- F6, "ಅಣ್ಣ" as "না". Not reproduced: on the local translator it came out as "ভাই" in Bengali, "भाई"
  in Hindi and "Brother" in English. Cause not established. A side observation from the same check:
  Bengali "দাদা" came out as "Grandpa" in English and "ಅಜ್ಜ" in Kannada, so address words are translated
  like ordinary words.
- F7, "Nothing sent yet." after a live turn with no tiles. From the code
  (`src/saathi/static/js/room-screen.js`) the line is hidden only when the turn produced at least one
  tile (`sentEmptyEl.hidden = sentChipsEl.childElementCount > 0`). Not reproduced in a browser. A fix
  needs new or changed interface text, which is not mine to add (the Bengali and Hindi text is
  reviewed by the author).
- Long speech. The tester's roughly 20 second instruction came through only in part. Saathi is built
  for one short direction at a time, and nothing here changes that. It also does not detect when a
  person speaks a different language from the one selected.
- Also seen, not related to the fixes: Bengali to Kannada with masking garbled a placeholder into
  "<ಐ. ಡಿ. 2>"; "our house third floor" reads the ordinal as a flat 3; two demo clips never built
  because Gnani returned 504; and the committed `eval/results/masking_ab.json` and the `docs/EVAL.md`
  tables use older scoring, so they are not comparable with the figures below.

Verification
- Gold set (30 utterances, `scripts/score_facts.py --split all`), before and after identical:
  precision 1.00, recall 0.95, 106 true positives, 0 false positives, 5 misses; landmarks 24 of 24.
- Demo set (50 clips, `scripts/review_demo_set.py`), output byte-identical before and after: 34 match
  in full, 16 do not (two of them never built, Gnani 504).
- Masking A/B on the same 90 gold pairs with the real IndicTrans2 (the extractor reads the translated
  text, so recall and extras are scored on the rider's sentence), before and after:

  | Arm | Recall | Wrong extras | All correct | Loanwords kept |
  |---|---|---|---|---|
  | A, plain translation | 0.701 to 0.705 | 66 to 68 | 11 to 11 of 90 | 128 to 128 of 255 |
  | B, masked | 0.805 to 0.812 | 66 to 66 | 14 to 14 of 90 | 162 to 165 of 255 |
  | C, masked with the tile fallback (what the app speaks) | 0.847 to 0.851 | 64 to 64 | 17 to 18 of 90 | 167 to 169 of 255 |

  Unverified masked turns stayed at 4 of 90 and landmarks at 72 of 72. The one worse cell is arm A's
  wrong extras (66 to 68). Arm A uses no masking, so the translator output is identical in both runs;
  the change is the extractor reading it. Two Bengali outputs where the model wrote "gate number 1" or
  "gate number 2" as "1 নম্বর দরজা" (door) are now read as a flat, and the same change reads one more
  correct flat ("বাড়ি নম্বর 14"). The scorer reads facts from the translation while the app reads
  them from what the speaker said, so the app is not affected.
- Checks on the finished code: ruff check and ruff format --check clean; mypy clean (181 files,
  including `scripts/number_accuracy.py`); pytest excluding model and torch tests 1346 passed; the
  model tests that run on this laptop 24 passed; `npm test` 96 passed and typecheck clean; the full
  Playwright suite 128 passed.
- New tests: `tests/test_masking.py` and `tests/test_facts.py` (extended),
  `tests/test_facts_door_numbers.py` and `tests/test_facts_landmark_edges.py` (new). They were
  written first and run red on the old code (for the landmark edges, 19 of 26 cases failed and 7
  already passed). A Bengali hundred-suffix guard was shown to fail when the guard was removed.

Checked offline only. The live translator, the live speech service and the tester's real voice were
not used, so a fix that passes here can still behave differently on the live site; the exact live
strings (500, 507, 50 and 99) were not reproduced.

For the author to decide
- Kannada to Hindi door sentences: keep the flag and the tile fallback as they are, or add a plain-text
  retry with a post-check for the number (a separate design).
- F5: whether to raise or restructure the landmark cap, once acronym landmarks are in the gold set.
- A flagged turn with no tile to speak: keep the plain translation with the warning line (now), speak
  nothing and ask the listener to wait for a repeat, or use the plain-text retry above. Whichever is
  chosen, "trust the facts above" has nothing to point at when there are no facts, and "Tap Repeat to
  hear it." replaces the warning when the browser does not start the audio.

## Second speech provider: ElevenLabs (2026-12-15)

Why a second provider. Saathi depended on one speech vendor for both speech steps; one 504 burst on
7 November left 5 of the 50 demo clips unbuilt. A second provider behind the same interface makes
that a configuration change, and gives a second measurement of what speech to text does to
delivery facts.

The seam. `saathi/speech.py` holds `SpeechClient` (transcribe, synthesize, aclose), `SpeechError`
and `LiveSpeechUnavailable`. `GnaniError` and the new `ElevenLabsError` are both `SpeechError`, so
the pipeline, the room routes and the app catch one type, and a 4xx from either provider still means
"record again". Rejected alternative: an `if provider == ...` inside the pipeline, which would have
spread the vendor through the turn logic. The parameter is still named `gnani` in `create_app` and
the routes, to keep the existing tests and the change small.

Choices in the client, each with the reason:
- The language is always sent to Scribe. Saathi knows it, and on the benchmark automatic detection
  was wrong on 3 of 20 clips, one of them fatal (Kannada written in Tamil script). Rejected: leaving
  detection on for code-mixed speech, where it chose English for a Kannada clip.
- Raw PCM is requested and wrapped into WAV in the client, then run through the same loudness
  normalisation as Gnani audio, so the browser and the volume do not change with the provider.
- One native voice per language from the ElevenLabs library, overridable by environment. The Gnani
  voice name the pipeline passes is ignored rather than mapped, because the two catalogues share
  nothing. Library voices may need a paid ElevenLabs plan through the API; this was not checked.
- eleven_v3 as the default speech model because the benchmark clips were made with it. For a live
  turn eleven_flash_v2_5 is the latency choice, but its Indian-language coverage was not checked.
  (Checked on 2026-12-16, see the next section: Flash is now used for English and Hindi only.)

What the benchmark can and cannot claim (eval/results/provider_benchmark.md). Each provider spoke
and transcribed its own clips, so a failure can come from either step; n = 20 and 18. The ElevenLabs
clips were made in ElevenLabs flows (generate, save as an asset, transcribe the asset). Transcribing the generated node directly returned the input text with the
speech model's own timings at zero cost, so those results were discarded and every transcript in
the file comes from a stored audio asset.

For the author to decide
- Whether Latin-script landmarks ("school") should be shown as they are, or respelt in the
  speaker's script before they reach the card.
- Whether to route by language (for example English and code-mixed turns to Scribe) once a run with
  the language sent exists.

## Text to speech model per language, and "Black" read as block (2026-12-16)

Measured through the app's client with `scripts/elevenlabs_eval.py` (results in eval/results,
files `elevenlabs_*`): the same 20 core clips, one premade voice for every language, Scribe with
the language sent.

Decision: Flash (eleven_flash_v2_5) for English and Hindi, eleven_v3 for every other language
(`saathi.elevenlabs.DEFAULT_TTS_MODELS`, overridable with `SAATHI_ELEVENLABS_TTS_MODELS`).
- Why not Flash everywhere: Scribe understood its Bengali and Kannada audio on 0 of 10 clips
  against 10 of 10 for eleven_v3 (Latin-script landmarks counted) on the same text, voice and
  recogniser. Flash's documented 32
  languages do not include either; the API returned 200 and audio anyway, so the failure is silent
  and would have reached riders as garbled speech.
- Why not eleven_v3 everywhere: Flash starts speaking in about 190 ms against 570-690 ms and
  finishes a sentence in under 0.4 s against 1.5-4.4 s, and it matched eleven_v3 on all 10 English
  and Hindi clips. The rider waits less on the two languages that carry most code-mixed speech.
- Tamil is on Flash's list but stays on eleven_v3 until measured: a documented language is not a
  measured one, which is the point of this entry.
- Rejected: eleven_multilingual_v2 as a middle ground. It is not faster than Flash, and its 29
  languages do not include Bengali or Kannada either (its latency numbers for them describe
  unsupported requests).

"Black" followed by a number now counts as a block. Scribe wrote spoken "block" as "Black" in
Kannada on two different voices and in Bengali once. A trigger in Saathi only produces a fact when a
number follows, so "black gate" and "black car" still produce nothing. This was found on the
benchmark clips and fixed after seeing them, so the re-scored numbers are optimistic by one clip;
the recordings run is the check on unseen audio.

For the author to decide
- Whether to try eleven_v3's conversational variant or a newer model for Bengali and Kannada, where
  the rider still waits 1.5-4.4 s for the sentence.
- Whether to stream text to speech in the app (the latency run used the streaming endpoint; the app
  waits for the whole clip).
