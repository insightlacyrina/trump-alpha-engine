"""Pinned local-model artifacts. They are downloaded to a private, git-ignored model directory."""

import argparse
import subprocess
from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest
from pathlib import Path

MODELS = (
    ("Qwen/Qwen2.5-1.5B-Instruct-GGUF", "91cad51170dc346986eccefdc2dd33a9da36ead9", (
        ("qwen2.5-1.5b-instruct-q4_k_m.gguf", "qwen2.5-1.5b-instruct-q4_k_m.gguf",
         "6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e"),
    )),
    ("Xenova/finbert", "8f269abebfdd9009d7d9b5e96af7e5c6bfe50b20", (
        ("onnx/model_quantized.onnx", "finbert/model.onnx",
         "56cd19c7068ca5670c326816845bb7d7edda508b68a228697a1460d0e821ce76"),
        ("tokenizer.json", "finbert/tokenizer.json", None),
        ("config.json", "finbert/config.json", None),
    )),
    ("Xenova/bge-small-en-v1.5", "ea104dacec62c0de699686887e3f920caeb4f3e3", (
        ("onnx/model_quantized.onnx", "bge-small-en-v1.5/model.onnx",
         "6c9c6101a956d62dfb5e7190c538226c0c5bb9cb27b651234b6df063ee7dbfe4"),
        ("tokenizer.json", "bge-small-en-v1.5/tokenizer.json", None),
        ("config.json", "bge-small-en-v1.5/config.json", None),
    )),
)


def verified(path: Path, sha256: str | None) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    if not sha256:
        return True
    with path.open("rb") as reader:
        return file_digest(reader, "sha256").hexdigest() == sha256


def ensure_assets(directory: Path, *, onnx_only: bool = False) -> None:
    def download(model: tuple) -> None:
        name, revision, entries = model
        for source, relative, digest in entries:
            destination = directory / relative
            if verified(destination, digest):
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            partial = destination.with_suffix(destination.suffix + ".partial")
            if not digest or not verified(partial, digest):
                print(f"Downloading {name}/{source}", flush=True)
                subprocess.run([
                    "curl", "--fail", "--silent", "--show-error", "--location", "--retry", "3",
                    "--connect-timeout", "20", "--continue-at", "-", "--output", str(partial),
                    f"https://huggingface.co/{name}/resolve/{revision}/{source}?download=true",
                ], check=True)
            if not verified(partial, digest):
                raise ValueError(f"Artifact verification failed: {partial}")
            partial.replace(destination)

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(download, MODELS[1:] if onnx_only else MODELS))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, default=Path("models"))
    parser.add_argument("--onnx-only", action="store_true")
    args = parser.parse_args()
    ensure_assets(args.directory, onnx_only=args.onnx_only)
