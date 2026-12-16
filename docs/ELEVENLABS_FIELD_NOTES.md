# Field notes: ElevenLabs speech in Indian delivery directions

From adding ElevenLabs as a second speech provider to Saathi, a voice interpreter that turns a
customer's spoken directions into checkable facts (cross, main, gate, floor, flat, landmark) for a
delivery rider who speaks another language. Measured on 16 December 2026 with
`scripts/elevenlabs_eval.py`, through the app's own client, on a free-plan key.

The test set is small and synthetic: 20 sentences in Bengali, English, Hindi and Kannada, 5 per
language, some code-mixed, with the expected facts written before any run. One premade voice spoke
every language. Real phone recordings are the next step. Every transcript is in
`eval/results/elevenlabs_*.md`.

## What worked

- **Scribe with the language given is strong on this task.** 17 of 20 sentences came back with
  exactly the expected facts, and the other 3 lost nothing that matters: the right landmark was
  written in Latin letters ("school" inside a Hindi sentence), which Saathi already reads.
- **Code-mixed speech is handled the way people speak it.** "Fourth cross, third main" inside a
  Kannada sentence came back as English words in Latin script rather than forced into Kannada
  spelling. For a fact extractor that is easier, not harder.
- **Flash is fast.** About 190 ms to the first audio byte in all four languages, from a laptop in
  Bengaluru.

## What broke, and what would have helped

1. **Flash accepts languages it does not support, silently.** Flash v2.5's 32 documented languages
   do not include Bengali or Kannada. The API still returned 200 and audio for both, read in an
   English accent: "দ্বিতীয় ক্রস, চতুর্থ মেইন" came back from Scribe as "Debedi curse, Kirtir man".
   Scribe understood 0 of 10 such clips, against 10 of 10 for eleven_v3 on the same text and voice.
   A developer choosing the fastest model for a real-time Indian app would ship this without
   noticing. A 4xx, or a warning header, for a text whose script the model does not cover would
   have caught it at the first request.

2. **Language detection on short code-mixed Indian sentences is unreliable.** Left to detect the
   language, Scribe was wrong on 4 of 20: two Bengali sentences heard as Hindi (landmarks lost) and a
   Kannada sentence heard as Telugu, written in Telugu script, with every fact lost. All four were
   right once the language was given. Apps that know the speaker's language should always pass it;
   the docs could say so for short utterances, and a confidence or "detected vs. requested" field
   would let apps catch the cases where they do not know it.

3. **"block" is written "Black".** In Kannada on two voices and in Bengali once, spoken "block"
   (an English loanword used in apartment addresses) came back as "Black". Saathi now reads "Black"
   followed by a number as a block. Biasing towards a short list of address words (block, flat,
   cross, main, gate) would remove this class of error for anyone in Indian logistics; Scribe's
   keyterm options were not tried in this run and are the next thing to test.

4. **eleven_v3 is slow to finish in Kannada.** 4.4 s for one short sentence, against 1.5-2.1 s in
   the other three languages. For a rider waiting at a gate, Kannada (Bengaluru's language) is the
   case that matters most, and it is the slowest.

5. **Library voices need a paid plan through the API.** The free plan answers 402 for a Voice
   Library voice, which is where the native Indian voices are. Reasonable, but it is the first error
   a student or a hackathon team meets, and the message could name the cause.

## What Saathi changed because of this

- The client always sends the language to Scribe.
- The speech model is chosen per language: Flash for English and Hindi, where it matched eleven_v3
  on every clip, and eleven_v3 for the rest. Tamil is on Flash's list but stays on eleven_v3 until
  it is measured.
- "Black" followed by a number counts as a block.

## What I would measure next

- Real phone recordings from native speakers, outdoors (`docs/RECORDING_KIT.md`), so both Scribe
  and the current provider hear the same audio.
- Whether a newer or conversational model brings Bengali and Kannada speech under a second.
- Cost per delivery conversation on each model.
