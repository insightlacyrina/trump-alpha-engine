from __future__ import annotations

import json
import logging
from pathlib import Path
from threading import RLock

LOGGER = logging.getLogger(__name__)


class OnnxText:
    def __init__(self, path: Path | None, task: str) -> None:
        self.path = path
        self.task = task
        self.session = None
        self.tokenizer = None
        self.labels = {}
        self._lock = RLock()
        self._failed = False

    @property
    def ready(self) -> bool:
        return bool(self.path and not self._failed
                    and all((self.path / name).is_file() for name in ("model.onnx", "tokenizer.json")))

    def infer(self, text: str) -> list[float] | dict[str, float] | None:
        if not self.ready or not text.strip():
            return None
        with self._lock:
            try:
                return self._infer(text)
            except (ImportError, ValueError, OSError, RuntimeError) as exc:
                LOGGER.warning("%s adapter unavailable (%s)", self.task, type(exc).__name__)
                self._failed = True
                return None

    def _infer(self, text: str) -> list[float] | dict[str, float]:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        if self.session is None:
            options = ort.SessionOptions()
            options.intra_op_num_threads = 2
            options.inter_op_num_threads = 1
            options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            assert self.path
            self.tokenizer = Tokenizer.from_file(str(self.path / "tokenizer.json"))
            self.tokenizer.enable_truncation(max_length=384)
            self.session = ort.InferenceSession(str(self.path / "model.onnx"), options,
                                                providers=["CPUExecutionProvider"])
            if (self.path / "config.json").is_file():
                self.labels = json.loads((self.path / "config.json").read_text()).get("id2label", {})
        encoded = self.tokenizer.encode(text[:16_000])
        all_inputs = {"input_ids": encoded.ids, "attention_mask": encoded.attention_mask,
                      "token_type_ids": encoded.type_ids}
        values = self.session.run(None, {
            item.name: np.asarray([all_inputs[item.name]], dtype=np.int64) for item in self.session.get_inputs()
        })[0]
        if self.task == "bge":
            vector = values[0, 0] if values.ndim == 3 else values[0]
            norm = np.linalg.norm(vector)
            if len(vector) != 384 or not norm or not np.isfinite(norm):
                raise ValueError("BGE output does not match configured vector space")
            return (vector / norm).astype(float).tolist()
        logits = values[0]
        probabilities = np.exp(logits - np.max(logits))
        probabilities /= probabilities.sum()
        labels = self.labels or {"0": "positive", "1": "negative", "2": "neutral"}
        return {label.lower(): float(probabilities[int(index)]) for index, label in labels.items()}
