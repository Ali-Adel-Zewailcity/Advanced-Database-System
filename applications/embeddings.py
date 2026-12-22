"""Optional CPU inference. The demo also works offline with the bundled sample."""

import hashlib
import json
from pathlib import Path
from urllib.request import urlopen

from .retail_common.catalog import product, PROMPTS

MODEL = "sentence-transformers/all-MiniLM-L6-v2"
ROOT = Path(__file__).resolve().parents[1] / ".models"
SAMPLE = Path(__file__).with_name("sample_embeddings.json")
FILES = {
    "model.onnx": (
        "onnx/model_quint8_avx2.onnx",
        "b941bf19f1f1283680f449fa6a7336bb5600bdcd5f84d10ddc5cd72218a0fd21",
    ),
    "tokenizer.json": (
        "tokenizer.json",
        "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
    ),
}


class Encoder:
    def __init__(self):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        ROOT.mkdir(exist_ok=True)
        for name, (remote, digest) in FILES.items():
            path = ROOT / name
            if not path.exists():
                with urlopen(
                    f"https://huggingface.co/{MODEL}/resolve/main/{remote}", timeout=120
                ) as response:
                    data = response.read()
                if hashlib.sha256(data).hexdigest() != digest:
                    raise ValueError(f"unexpected pretrained model file {name}")
                path.write_bytes(data)
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError(f"incorrect cached model file {name}")
        self.tokenizer = Tokenizer.from_file(str(ROOT / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=256)
        self.tokenizer.enable_padding()
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(ROOT / "model.onnx"), opts, providers=["CPUExecutionProvider"]
        )

    def encode(self, texts):
        import numpy as np

        vectors = []
        for i in range(0, len(texts), 32):
            batch = self.tokenizer.encode_batch(texts[i : i + 32])
            inputs = {
                name: np.array([getattr(row, attr) for row in batch], dtype=np.int64)
                for name, attr in [
                    ("input_ids", "ids"),
                    ("attention_mask", "attention_mask"),
                    ("token_type_ids", "type_ids"),
                ]
            }
            hidden = self.session.run(None, inputs)[0]
            pooled = (hidden * inputs["attention_mask"][:, :, None]).sum(axis=1)
            vectors.extend(
                (pooled / np.linalg.norm(pooled, axis=1, keepdims=True)).tolist()
            )
        return vectors


def sample():
    return json.loads(SAMPLE.read_text())


if __name__ == "__main__":
    texts = [product(i)[2] for i in range(1, 65)]
    vectors = Encoder().encode(texts + list(PROMPTS))
    payload = dict(
        model=MODEL,
        dimension=384,
        products=[
            dict(source_id=i + 1, text=t, vector=vectors[i])
            for i, t in enumerate(texts)
        ],
        queries=dict(zip(PROMPTS, vectors[len(texts) :])),
    )
    SAMPLE.write_text(json.dumps(payload, separators=(",", ":")) + "\n")
