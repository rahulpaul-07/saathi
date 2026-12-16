"""Live ElevenLabs measurements through Saathi's own client. Spends credits; plans first.

  uv run --no-sync python scripts/elevenlabs_eval.py bench           price the run, send nothing
  uv run --no-sync python scripts/elevenlabs_eval.py bench --yes     language passed vs detected
  uv run --no-sync python scripts/elevenlabs_eval.py bench --forced-only --yes
      --tts-model eleven_flash_v2_5                    another model, language passed only
  uv run --no-sync python scripts/elevenlabs_eval.py report          rescore saved runs, no credits
  uv run --no-sync python scripts/elevenlabs_eval.py latency --yes   first-byte time per model
  uv run --no-sync python scripts/elevenlabs_eval.py voices          premade voices this key may use
  uv run --no-sync python scripts/elevenlabs_eval.py sheet --langs kn hi --speaker s1
  uv run --no-sync python scripts/elevenlabs_eval.py recordings --yes

Needs ELEVENLABS_API_KEY (and GNANI_API_KEY to compare Gnani on recordings). Logic and tests live
in saathi.evaluation.elevenlive; docs/RECORDING_KIT.md explains the recordings run.
"""

import sys
from pathlib import Path

from saathi.evaluation.elevenlive import main

if __name__ == "__main__":
    sys.exit(main(root=Path(__file__).resolve().parent.parent))
