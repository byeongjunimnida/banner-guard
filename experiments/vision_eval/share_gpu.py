"""GPU 시간 나눠 쓰기 실측: 판독 서버 순서(자르기 -> VLM -> PaddleOCR)를 한 프로세스, GPU 1장에서 그대로 돌린다.

사용: .venv_paddlegpu\\Scripts\\python share_gpu.py <vlm: 7b|2b> <det: default|1280>
  - 7b: 판독 서버의 Qwen2.5-VL-7B 4bit (vision_server/engines.py 그대로)
  - 2b: Qwen3-VL-2B bf16 (양자화 없음)
  - det 1280: Paddle 글자 위치 찾기 입력의 긴 변을 1280px로 제한 (메모리 줄이기)
각 단계가 끝날 때마다 그 단계의 작업 메모리를 비운다 (torch, paddle 각각).
결과: out/results/share_<vlm>_<det>_{vlm,paddle}__crop.json (판독 원본 사진으로 다시 잘라서 판독)
      out/results/meta/share_<vlm>_<det>.json (단계별 시간·메모리)
"""
import json
import sys
import time

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2]))   # banner_guard
import torch  # noqa: E402  (paddle 보다 먼저)
from PIL import Image, ImageOps  # noqa: E402

from vision_server import engines  # noqa: E402
from common import RESULTS, image_paths  # noqa: E402

vlm_name, det = sys.argv[1], sys.argv[2]
tag = f"share_{vlm_name}_{det}"
gb = lambda b: round(b / 1e9, 2)  # noqa: E731
free = lambda: gb(torch.cuda.mem_get_info()[0])  # noqa: E731


class Qwen3Small(engines.QwenReader):
    """QwenReader 와 같은 프롬프트·후처리로 Qwen3-VL-2B 를 돌린다."""
    name = "qwen3_2b"

    def __init__(self):
        from transformers import AutoProcessor, Qwen3VLForConditionalGeneration
        mid = "Qwen/Qwen3-VL-2B-Instruct"
        self.model = Qwen3VLForConditionalGeneration.from_pretrained(mid, device_map="cuda", dtype=torch.bfloat16)
        self.proc = AutoProcessor.from_pretrained(mid, min_pixels=256 * 32 * 32, max_pixels=1600 * 32 * 32)


t0 = time.time()
cropper = engines.BannerCropper()
vlm = engines.QwenReader() if vlm_name == "7b" else Qwen3Small()
import paddle  # noqa: E402
from paddleocr import PaddleOCR  # noqa: E402

det_kw = {} if det == "default" else {"text_det_limit_side_len": int(det), "text_det_limit_type": "max"}
ocr = PaddleOCR(lang="korean", use_doc_orientation_classify=False, use_doc_unwarping=False,
                use_textline_orientation=False, device="gpu:0", **det_kw)
print(f"loaded in {time.time() - t0:.0f}s, free {free()}GB", flush=True)

out_vlm, out_paddle, rows = {}, {}, []
for i, (name, path) in enumerate(image_paths("orig").items()):
    full = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    t = time.time()
    img, _ = cropper.crop(full)
    t_crop, free_before_vlm = time.time() - t, free()
    t = time.time()
    r = vlm.read(img)                                    # 끝나면 torch 작업 메모리 비움 (QwenReader 안에서)
    t_vlm, free_before_paddle = time.time() - t, free()
    t = time.time()
    res = ocr.predict(__import__("numpy").array(img)[:, :, ::-1])
    paddle_text = "\n".join(res[0]["rec_texts"]) if res else ""
    paddle.device.cuda.empty_cache()                     # paddle 이 쥔 빈 메모리도 돌려준다
    t_paddle = time.time() - t
    out_vlm[name] = {"text": r["text"], "seconds": round(t_vlm, 2), "parsed": {"business_name": r["business_name"]}}
    out_paddle[name] = {"text": paddle_text, "seconds": round(t_paddle, 2)}
    rows.append({"crop": round(t_crop, 1), "vlm": round(t_vlm, 1), "paddle": round(t_paddle, 1),
                 "free_before_vlm": free_before_vlm, "free_before_paddle": free_before_paddle})
    print(name, rows[-1], flush=True)

for kind, data in (("vlm", out_vlm), ("paddle", out_paddle)):
    (RESULTS / f"{tag}_{kind}__crop.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
n = len(rows)
meta = {k: round(sum(r[k] for r in rows[1:]) / (n - 1), 1) for k in ("crop", "vlm", "paddle")}   # 첫 장은 준비 시간 섞임
meta |= {"total": round(meta["crop"] + meta["vlm"] + meta["paddle"], 1),
         "min_free_before_paddle": min(r["free_before_paddle"] for r in rows),
         "paddle_peak_gb": gb(paddle.device.cuda.max_memory_allocated()),
         "torch_peak_gb": gb(torch.cuda.max_memory_allocated())}
(RESULTS / "meta").mkdir(exist_ok=True)
(RESULTS / "meta" / f"{tag}.json").write_text(json.dumps(meta), encoding="utf-8")
print("SUMMARY", tag, meta)
