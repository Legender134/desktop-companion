"""Run CUDA BiRefNet inference over a newline-delimited JSON pipe."""

from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, TextIO


def _target_size(width: int, height: int) -> tuple[int, int]:
    scale = 2048 / max(width, height)
    target_h = max(32, round(height * scale / 32) * 32)
    target_w = max(32, round(width * scale / 32) * 32)
    return target_h, target_w


def _load_model() -> Any:
    import torch
    from transformers import AutoModelForImageSegmentation

    model_dir = os.environ.get(
        "PET_BIREFNET_HR_DIR",
        str(Path.home() / '.cache/pet-matting-sota/birefnet_hr_matting'),
    )
    return AutoModelForImageSegmentation.from_pretrained(
        model_dir,
        trust_remote_code=True,
        local_files_only=True,
    ).to("cuda", dtype=torch.float16).eval()


def _predict_alpha(model: Any, input_path: Path, alpha_path: Path) -> None:
    import cv2
    import numpy as np
    import torch
    from PIL import Image

    with Image.open(input_path) as source:
        original_size = source.size
        target_h, target_w = _target_size(*original_size)
        resized = source.convert("RGB").resize((target_w, target_h), Image.Resampling.BILINEAR)
        rgb = np.asarray(resized, dtype=np.float32) / 255.0

    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
    normalized = (rgb - mean) / std
    inputs = torch.from_numpy(normalized).permute(2, 0, 1).unsqueeze(0).to("cuda", dtype=torch.float16)
    with torch.inference_mode():
        outputs = model(inputs)
        alpha = outputs[-1].sigmoid()[0, 0].float().cpu().numpy()
    del outputs, inputs
    if torch.cuda.memory_reserved() > 4 * 1024 * 1024 * 1024:
        torch.cuda.empty_cache()

    alpha = cv2.resize(alpha, original_size, interpolation=cv2.INTER_LINEAR)
    alpha_u8 = np.clip(alpha * 255.0, 0.0, 255.0).astype(np.uint8)
    with TemporaryDirectory(dir=alpha_path.parent, prefix=".birefnet-") as tmp_dir:
        temp_path = Path(tmp_dir) / "alpha.png"
        Image.fromarray(alpha_u8).save(temp_path, compress_level=1)
        temp_path.replace(alpha_path)


def _serve(protocol_stdout: TextIO) -> None:
    model = _load_model()
    for line in sys.stdin:
        try:
            request = json.loads(line)
            command = request.get("cmd")
            if command == "quit":
                return
            if command is None:
                _predict_alpha(model, Path(request["input_path"]), Path(request["alpha_path"]))
            elif command != "ping":
                raise ValueError(f"Unknown command: {command!r}")
            result = {"ok": True}
        except Exception as exc:
            traceback.print_exc()
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(result), file=protocol_stdout, flush=True)


if __name__ == "__main__":
    # Reserve the original pipe for replies, including when native libraries
    # write progress directly to file descriptor 1 during model loading.
    with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8") as protocol_stdout:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        _serve(protocol_stdout)
