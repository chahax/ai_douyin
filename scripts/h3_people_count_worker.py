"""Local H3 quality worker. One local Qwen load, independent single-turn inputs."""

import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
from src.content_factory import visual_people_count as people  # noqa: E402

MODEL = ROOT / ".local_models/video_analysis/Qwen3-VL-4B-Instruct"


class LocalVision:
    def __init__(self):
        os.environ.update(
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            TOKENIZERS_PARALLELISM="false",
            HF_HUB_DISABLE_TELEMETRY="1",
        )
        import torch
        from transformers import AutoProcessor, BitsAndBytesConfig, Qwen3VLForConditionalGeneration

        self.processor = AutoProcessor.from_pretrained(MODEL, local_files_only=True)
        self.processor.image_processor.size = dict(shortest_edge=65536, longest_edge=276480)
        self.model = Qwen3VLForConditionalGeneration.from_pretrained(
            MODEL,
            dtype=torch.bfloat16,
            device_map="cuda:0",
            local_files_only=True,
            low_cpu_mem_usage=True,
            attn_implementation="sdpa",
            quantization_config=BitsAndBytesConfig(
                load_in_4bit=True,
                bnb_4bit_quant_type="nf4",
                bnb_4bit_use_double_quant=True,
                bnb_4bit_compute_dtype=torch.bfloat16,
            ),
        ).eval()

    def __call__(self, images, prompt, limit):
        import torch

        content = [{"type": "image", "image": image} for image in images]
        content.append({"type": "text", "text": prompt})
        tokens = self.processor.apply_chat_template(
            [{"role": "user", "content": content}],
            tokenize=True,
            add_generation_prompt=True,
            return_dict=True,
            return_tensors="pt",
        ).to(self.model.device)
        with torch.inference_mode():
            result = self.model.generate(**tokens, max_new_tokens=limit, do_sample=False)
        return self.processor.decode(result[0, tokens.input_ids.shape[1] :], skip_special_tokens=True)


def save(path, obj):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(obj, stream, ensure_ascii=False, indent=2)


def run(request_path, output_path, ask=None):
    from PIL import Image

    ref = people.bind(request_path)
    request = json.loads(people.checked_path(ref).read_text(encoding="utf-8-sig"))
    spec = request["people_count"]
    pictures = []
    for key in ("grid", "tail"):
        with Image.open(people.checked_path(request[key])) as original:
            picture = original.convert("RGB")
            picture.thumbnail((768, 1280))
            pictures.append(picture)
    if ask is None:
        ask = LocalVision()
    count_path = output_path.with_name("PEOPLE_COUNT.json")
    try:
        scan = people.scan(people.Detector(), spec["video"], spec["frames"])
        answers = people.blind_review(spec, scan, ask)
        report = dict(
            request=ref,
            model=MODEL.name,
            scan=scan,
            answers=answers,
            verdict=people.evaluate(spec, scan, answers),
        )
    except Exception as error:
        # A missing detector must never silently turn into a clean shot.
        # OpenCV and ONNX Runtime also have native exception types.
        report = dict(
            request=ref, error=type(error).__name__, detail=str(error)[:300], verdict={"status": "unverified"}
        )
    save(count_path, report)
    raw = ask(pictures, request["prompt"], 950)
    save(output_path, dict(request=ref, raw=raw, people_count=people.bind(count_path)))


if __name__ == "__main__":
    run(Path(sys.argv[1]), Path(sys.argv[2]))
