# Recording kit: real voices for the provider comparison

The provider benchmark so far used synthetic speech, and each provider heard its own voices. This
kit collects real people reading the same clip-set sentences into their own phones, so both
recognisers are scored on the same recordings.

## What a volunteer does (about five minutes)

1. Gets a reading sheet for their language:
   `uv run --no-sync python scripts/elevenlabs_eval.py sheet --langs kn --speaker s3`
2. Reads each line once into the phone's voice recorder, the way they would say it to a rider:
   normal speed, outdoors or wherever they are, mixing in English as they usually would.
3. Names each file `<speaker>-<clip id>` (for example `s3-kn-bakery.m4a`) and sends them over.

Speakers are labelled s1, s2, ... and never by name. The sentences are made-up addresses from
`demo/clip_set.json`, so no one's real address is recorded. Ask before recording anyone and tell
them the audio is sent to ElevenLabs and Gnani for transcription and is not published.

## What the author does

1. Converts the files to 16 kHz mono WAV (both providers accept it):
   `uv run --no-sync python scripts/convert_recording.py --batch <incoming> eval/audio/recordings`
2. Writes `eval/audio/recordings/manifest.csv`. The `sheet` command prints a template; fill in
   `phone` (for example "Redmi Note 12") and `place` ("street", "hostel room", "bike").
3. Checks the plan, then runs it:
   `uv run --no-sync python scripts/elevenlabs_eval.py recordings` and again with `--yes`.
   ElevenLabs always runs; Gnani runs too when `GNANI_API_KEY` is set.

`eval/audio/` is git-ignored, so the recordings never reach the repository. The results file
holds transcripts of the scripted sentences, speaker labels, phone and place, nothing else.

## How much is enough

Five speakers per language, five sentences each, is 25 recordings per language. That is still
small: one recording either way moves a language's score by 4 points, so report counts ("19 of
25"), not percentages, and do not compare languages with each other on this alone.
