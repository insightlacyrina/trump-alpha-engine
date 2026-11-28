from __future__ import annotations

import argparse
import json
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("file", type=Path)
    parser.add_argument("--model", default="tiny.en")
    parser.add_argument("--cache", default="models/whisper")
    args = parser.parse_args()

    from faster_whisper import WhisperModel

    model = WhisperModel(args.model, device="cpu", compute_type="int8", cpu_threads=2, download_root=args.cache)
    segments, _ = model.transcribe(str(args.file), beam_size=1, vad_filter=True)
    text = "\n".join(f"[{segment.start:.1f}s] {segment.text.strip()}" for segment in segments)
    print(json.dumps(text, ensure_ascii=False))


if __name__ == "__main__":
    main()
