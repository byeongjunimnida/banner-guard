"""2단계: 엔진별 판독. 사용: python run_ocr.py <engine> [orig|crop ...]
  engine: windows(앱 Python 3.15로 실행) | paddle | easyocr | qwen
결과: out/results/<engine>__<variant>.json  {사진: {"text", "seconds", (qwen) "parsed"}}
첫 장은 모델 준비 시간이 섞이므로 같은 사진을 한 번 미리 돌린다(warm-up) -> 시간 비교를 공정하게.
"""
import json
import re
import sys
import time

import numpy as np

from common import image_paths, load_rgb, save_result

QWEN_ID = "Qwen/Qwen2.5-VL-7B-Instruct"
QWEN_PROMPT = (
    "사진 속 현수막(또는 벽보)에 인쇄된 글자를 읽어라. 아래 JSON 하나만 출력한다.\n"
    '{"all_text": "보이는 글자를 줄바꿈(\\n)으로 구분해 그대로", '
    '"business_name": "광고하는 업체 이름", "phones": ["광고에 적힌 전화번호"]}\n'
    "규칙: 확실히 읽히지 않는 글자는 추측해서 채우지 말고 빈 문자열이나 빈 목록으로 둔다. "
    "전화번호는 보이는 숫자만 적는다."
)


def windows_engine():
    sys.path.insert(0, str(__import__("common").ROOT))
    from app.ocr import run_ocr_batch

    def run_all(paths: dict) -> dict:
        t = time.time()
        res = run_ocr_batch([str(p) for p in paths.values()])     # 앱과 똑같은 방식 (배율·조각 판독 포함)
        per = (time.time() - t) / max(1, len(paths))
        return {n: {"text": res[str(p)].text, "seconds": round(per, 2)} for n, p in paths.items()}
    return run_all


def per_image_engine(read):
    """read(PIL 이미지) -> (text, extra) 를 사진마다 돌리는 공통 반복."""
    def run_all(paths: dict) -> dict:
        first = next(iter(paths.values()), None)
        if first is not None:
            read(load_rgb(first))                                  # warm-up
        out = {}
        for n, p in paths.items():
            t = time.time()
            text, extra = read(load_rgb(p))
            out[n] = {"text": text, "seconds": round(time.time() - t, 2)} | extra
            print(f"  {n}: {time.time() - t:.1f}s  {text[:60]!r}")
        return out
    return run_all


def paddle_engine(device="cpu"):
    # Windows에서 paddle을 torch보다 먼저 불러오면 torch DLL(shm.dll) 로드가 실패한다.
    # paddleocr 내부(modelscope)가 torch를 불러오므로 torch를 먼저 올려 둔다.
    import torch  # noqa: F401
    from paddleocr import PaddleOCR
    ocr = PaddleOCR(lang="korean", use_doc_orientation_classify=False, use_doc_unwarping=False,
                    use_textline_orientation=False, device=device,
                    # paddle 3.3 CPU판의 oneDNN 가속이 Windows에서 NotImplementedError를 내 끈다
                    enable_mkldnn=False)

    def read(img):
        res = ocr.predict(np.array(img)[:, :, ::-1])               # Paddle 은 BGR 배열
        return "\n".join(res[0]["rec_texts"]) if res else "", {}
    return per_image_engine(read)


def easyocr_engine():
    import easyocr
    reader = easyocr.Reader(["ko", "en"], gpu=True)

    def read(img):
        return "\n".join(reader.readtext(np.array(img), detail=0, paragraph=False)), {}
    return per_image_engine(read)


def qwen_engine(model_id=QWEN_ID, quant="4bit", compute="fp16"):
    """Qwen 계열 VLM. quant: '4bit'(NF4) | 'none'(양자화 없음). compute: 계산 정밀도 'fp16' | 'bf16'.
    Qwen2.5-VL-3B 를 fp16 으로 계산하면 15장 중 5장이 '!!!!' 로 깨졌다 (fp16 범위 초과 -> 수치 오류).
    bf16 은 fp16 과 크기는 같지만 표현 범위가 넓어 이런 오류가 없다 (RTX 30 시리즈부터 지원).
    이미지 토큰 상한은 모델이 달라도 같게(최대 1600개) 맞춰 공정하게 비교한다.
    Qwen2.5-VL 은 토큰 1개 = 28x28 픽셀, Qwen3-VL 은 32x32 픽셀."""
    import os
    # transformers 5.x 는 허브의 가속 커널(liger 등)을 자동으로 받아 쓰는데, 그 커널은 Windows에 없는 triton 이 필요하다.
    os.environ.setdefault("USE_HUB_KERNELS", "NO")
    import torch
    import transformers
    from transformers import AutoProcessor, BitsAndBytesConfig
    qwen3 = "Qwen3-VL" in model_id
    cls = transformers.Qwen3VLForConditionalGeneration if qwen3 else transformers.Qwen2_5_VLForConditionalGeneration
    dtype = torch.bfloat16 if compute == "bf16" else torch.float16
    kw = {"dtype": dtype}
    if quant == "4bit":
        # 큰 모델을 8GB GPU에 올리기 위해 4비트로 줄여 불러온다 (NF4 양자화)
        kw["quantization_config"] = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                                       bnb_4bit_compute_dtype=dtype)
    torch.cuda.reset_peak_memory_stats()
    model = cls.from_pretrained(model_id, device_map="cuda", **kw)
    META["weights_gb"] = round(torch.cuda.memory_allocated() / 1e9, 2)
    # 이미지 토큰 수 상한: 크면 작은 글씨를 잘 읽지만 메모리·시간이 는다
    # 주의: size={...} 로 주면 Qwen2.5-VL 설정 파일의 max_pixels(1280만 픽셀)가 우선해 무시된다 ->
    # 사진이 거의 원본 크기로 들어가 GPU 메모리 11.9GB(8GB 초과), 판독 품질도 떨어졌다 (실측).
    # min_pixels/max_pixels 로 주면 두 모델 모두 설정 파일 값을 덮어쓴다.
    px = 32 if qwen3 else 28
    proc = AutoProcessor.from_pretrained(model_id, min_pixels=256 * px * px, max_pixels=1600 * px * px)

    def read(img):
        msgs = [{"role": "user", "content": [{"type": "image"}, {"type": "text", "text": QWEN_PROMPT}]}]
        prompt = proc.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
        inputs = proc(text=[prompt], images=[img], return_tensors="pt").to("cuda")
        # 실제로 모델에 들어간 이미지 토큰 수 (설정이 먹었는지 확인용: 1600 이하여야 함)
        tokens = int(inputs["image_grid_thw"].prod(-1).sum()) // (proc.image_processor.merge_size ** 2)
        with torch.no_grad():
            gen = model.generate(**inputs, max_new_tokens=600, do_sample=False)   # 매번 같은 답 (재현성)
        raw = proc.batch_decode(gen[:, inputs.input_ids.shape[1]:], skip_special_tokens=True)[0]
        m = re.search(r"\{.*\}", raw, re.S)
        try:
            parsed = json.loads(m.group(0)) if m else {}
        except json.JSONDecodeError:
            parsed = {}
        text = parsed.get("all_text") or raw
        phones = parsed.get("phones") or []
        return (text + ("\n" + "\n".join(map(str, phones)) if phones else ""),
                {"parsed": parsed, "raw": raw, "image_tokens": tokens})
    return per_image_engine(read)


META: dict = {}   # 엔진별 측정값 (GPU 메모리 등) -> out/results/meta/<engine>.json

ENGINES = {
    "windows": windows_engine, "paddle": paddle_engine, "easyocr": easyocr_engine, "qwen": qwen_engine,
    # 2차 비교: GPU판 PaddleOCR(.venv_paddlegpu 에서 실행), 작은 VLM
    "paddlegpu": lambda: paddle_engine("gpu:0"),
    "qwen25_3b": lambda: qwen_engine("Qwen/Qwen2.5-VL-3B-Instruct", "4bit", "bf16"),
    "qwen3_4b": lambda: qwen_engine("Qwen/Qwen3-VL-4B-Instruct", "4bit", "bf16"),
    "qwen3_2b": lambda: qwen_engine("Qwen/Qwen3-VL-2B-Instruct", "none", "bf16"),   # 2B는 양자화 없이도 4GB대
}

if __name__ == "__main__":
    engine = sys.argv[1]
    variants = sys.argv[2:] or ["orig", "crop"]
    run_all = ENGINES[engine]()
    for v in variants:
        paths = image_paths(v)
        print(f"[{engine} / {v}] {len(paths)}장")
        print("  ->", save_result(engine, v, run_all(paths)))
    if engine == "paddlegpu":   # paddle 은 torch 와 메모리를 따로 관리하므로 paddle 쪽 값을 읽는다
        import paddle
        META["peak_gb"] = round(paddle.device.cuda.max_memory_allocated() / 1e9, 2)
        META["peak_reserved_gb"] = round(paddle.device.cuda.max_memory_reserved() / 1e9, 2)
    elif "torch" in sys.modules and sys.modules["torch"].cuda.is_available():
        META["peak_gb"] = round(sys.modules["torch"].cuda.max_memory_allocated() / 1e9, 2)
    if META:
        (meta_dir := __import__("common").RESULTS / "meta").mkdir(parents=True, exist_ok=True)
        (meta_dir / f"{engine}.json").write_text(json.dumps(META), encoding="utf-8")
        print("  meta", META)
