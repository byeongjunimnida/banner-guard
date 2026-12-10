"""판독 서버의 모델들. experiments/vision_eval 실험에서 고른 구성을 그대로 옮겼다.

  BannerCropper : Grounding DINO(현수막 찾기) -> SAM(외곽선) -> OpenCV 원근 보정(정면으로 펴기)
  QwenReader    : Qwen2.5-VL-7B (4비트, GPU) - 글자 + 업체명 + 번호를 JSON으로
  PaddleReader  : PaddleOCR PP-OCRv5 한국어 (GPU) - 글자만. Qwen 번호 교차 확인용

Windows 주의 (실험에서 확인한 것):
  - transformers 를 불러오기 전에 USE_HUB_KERNELS=NO (허브 가속 커널이 Windows에 없는 triton 을 요구)
  - paddle 보다 torch 를 먼저 불러온다 (반대면 torch DLL 로드 실패)
  - cv2.imwrite 는 한글 경로에서 조용히 실패 -> 이 서버는 파일로 저장하지 않고 메모리에서만 다룬다
"""
import os

os.environ.setdefault("USE_HUB_KERNELS", "NO")

import json  # noqa: E402
import re  # noqa: E402

import cv2  # noqa: E402
import numpy as np  # noqa: E402
import torch  # noqa: E402  (paddle 보다 먼저)
from PIL import Image  # noqa: E402

DEV = "cuda" if torch.cuda.is_available() else "cpu"
CROP_DTYPE = torch.float16 if DEV == "cuda" else torch.float32   # CPU는 fp16 연산이 느리다

DINO_ID = "IDEA-Research/grounding-dino-tiny"
SAM_ID = "facebook/sam-vit-base"
QWEN_ID = "Qwen/Qwen2.5-VL-7B-Instruct"

DETECT_PROMPT = "banner. poster."
DETECT_THRESHOLD = 0.25   # 이보다 낮으면 '현수막 못 찾음' -> 원본 사진으로 판독
WORK_SIDE = 1600          # 찾기·마스크는 축소본으로 (속도). 펴기는 원본 해상도에서.
OUT_SIDE = 2000           # 판독에 넘기는 사진의 긴 변 (앱 OCR 기준 크기와 같게)

QWEN_PROMPT = (
    "사진 속 현수막(또는 벽보)에 인쇄된 글자를 읽어라. 아래 JSON 하나만 출력한다.\n"
    '{"all_text": "보이는 글자를 줄바꿈(\\n)으로 구분해 그대로", '
    '"business_name": "광고하는 업체 이름", "phones": ["광고에 적힌 전화번호"]}\n'
    "규칙: 확실히 읽히지 않는 글자는 추측해서 채우지 말고 빈 문자열이나 빈 목록으로 둔다. "
    "전화번호는 보이는 숫자만 적는다."
)


def shrink(img: Image.Image, side: int) -> Image.Image:
    img = img.copy()
    img.thumbnail((side, side))
    return img


class BannerCropper:
    def __init__(self):
        from transformers import AutoModelForZeroShotObjectDetection, AutoProcessor, SamModel, SamProcessor
        # CPU에 올려 두고 자를 때만 GPU로 옮긴다 (아래 crop 참고).
        # GPU에서는 반정밀도(fp16)로: 메모리가 절반(1.1GB -> 0.55GB)이라 Qwen 옆 빈자리(약 1GB)에 들어간다.
        self.dproc = AutoProcessor.from_pretrained(DINO_ID)
        self.dmodel = AutoModelForZeroShotObjectDetection.from_pretrained(DINO_ID, dtype=CROP_DTYPE).eval()
        self.sproc = SamProcessor.from_pretrained(SAM_ID)
        self.smodel = SamModel.from_pretrained(SAM_ID, dtype=CROP_DTYPE).eval()

    def _move(self, device: str) -> None:
        self.dmodel.to(device)
        self.smodel.to(device)
        if device == "cpu" and DEV == "cuda":
            torch.cuda.empty_cache()   # PyTorch가 쥐고 있던 빈 GPU 메모리를 실제로 돌려준다

    def _detect(self, img: Image.Image):
        inputs = self.dproc(images=img, text=DETECT_PROMPT, return_tensors="pt").to(DEV, CROP_DTYPE)
        with torch.no_grad():
            out = self.dmodel(**inputs)
        out.logits, out.pred_boxes = out.logits.float(), out.pred_boxes.float()   # 후처리는 fp32로
        res = self.dproc.post_process_grounded_object_detection(
            out, inputs.input_ids, threshold=DETECT_THRESHOLD, text_threshold=0.2, target_sizes=[img.size[::-1]])[0]
        if len(res["scores"]) == 0:
            return None, 0.0
        i = int(res["scores"].argmax())   # 신고 사진은 대상이 크게 찍힘 -> 점수 1등 상자 하나만
        return [float(v) for v in res["boxes"][i]], float(res["scores"][i])

    def _mask(self, img: Image.Image, box) -> np.ndarray:
        inputs = self.sproc(img, input_boxes=[[box]], return_tensors="pt").to(DEV, CROP_DTYPE)
        with torch.no_grad():
            out = self.smodel(**inputs)
        masks = self.sproc.image_processor.post_process_masks(
            out.pred_masks.float().cpu(), inputs["original_sizes"].cpu(), inputs["reshaped_input_sizes"].cpu())[0][0]
        best = int(out.iou_scores[0, 0].argmax())   # 후보 마스크 3개 중 예측 품질이 가장 높은 것
        return masks[best].numpy().astype(np.uint8)

    @staticmethod
    def _quad(mask: np.ndarray) -> np.ndarray:
        """마스크 외곽선 -> 꼭짓점 4개 (좌상·우상·우하·좌하). 4개로 안 줄면 회전 사각형으로."""
        cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        hull = cv2.convexHull(max(cnts, key=cv2.contourArea))
        peri = cv2.arcLength(hull, True)
        pts = None
        for eps in (0.01, 0.02, 0.03, 0.05, 0.08):
            poly = cv2.approxPolyDP(hull, eps * peri, True)
            if len(poly) == 4:
                pts = poly.reshape(4, 2).astype(np.float32)
                break
        if pts is None:
            pts = cv2.boxPoints(cv2.minAreaRect(hull)).astype(np.float32)
        s, d = pts.sum(1), np.diff(pts, axis=1).ravel()
        return np.array([pts[s.argmin()], pts[d.argmin()], pts[s.argmax()], pts[d.argmax()]], np.float32)

    @staticmethod
    def _warp(full: np.ndarray, quad: np.ndarray) -> np.ndarray:
        tl, tr, br, bl = quad
        w = int(max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl)))
        h = int(max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr)))
        k = min(1.0, OUT_SIDE / max(w, h, 1))
        w, h = max(1, int(w * k)), max(1, int(h * k))
        m = cv2.getPerspectiveTransform(quad, np.float32([[0, 0], [w, 0], [w, h], [0, h]]))
        return cv2.warpPerspective(full, m, (w, h), flags=cv2.INTER_CUBIC)

    def crop(self, full: Image.Image) -> tuple[Image.Image, dict]:
        """현수막을 잘라 정면으로 편 사진과 정보를 돌려준다. 못 찾으면 원본(축소본)을 그대로.

        GPU 8GB에 Qwen(6.25GB)이 올라가면 빈자리가 약 1GB뿐이다. DINO·SAM을 fp32(1.1GB)로 함께 두면 넘쳐서
        Windows가 GPU 메모리를 시스템 메모리로 넘기고, 자르기가 1.4초 -> 21초로 느려졌다 (측정).
        그래서 fp16으로 줄이고, 자르는 동안만 GPU에 올렸다가 끝나면 CPU로 내린다.
        (CPU에서 자르기는 11.5초라 더 느렸다.)"""
        small = shrink(full, WORK_SIDE)
        self._move(DEV)
        try:
            box, score = self._detect(small)
            mask = self._mask(small, box) if box is not None else None
        finally:
            self._move("cpu")
        if box is None:
            return shrink(full, OUT_SIDE), {"found": False, "score": 0.0}
        quad = self._quad(mask) * (full.width / small.width)
        return Image.fromarray(self._warp(np.array(full), quad)), {"found": True, "score": round(score, 3)}


class QwenReader:
    name = "qwen"

    def __init__(self):
        from transformers import AutoProcessor, BitsAndBytesConfig, Qwen2_5_VLForConditionalGeneration
        # 7B 모델(16GB)을 8GB GPU에 올리기 위해 4비트(NF4)로 줄여 불러온다
        self.model = Qwen2_5_VLForConditionalGeneration.from_pretrained(
            QWEN_ID, device_map="cuda",
            quantization_config=BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                                   bnb_4bit_compute_dtype=torch.float16))
        # 이미지 토큰 수 상한: 크면 작은 글씨를 잘 읽지만 메모리·시간이 는다
        self.proc = AutoProcessor.from_pretrained(QWEN_ID, min_pixels=256 * 28 * 28, max_pixels=1600 * 28 * 28)

    def read(self, img: Image.Image) -> dict:
        msgs = [{"role": "user", "content": [{"type": "image"}, {"type": "text", "text": QWEN_PROMPT}]}]
        prompt = self.proc.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
        inputs = self.proc(text=[prompt], images=[img], return_tensors="pt").to("cuda")
        with torch.no_grad():
            gen = self.model.generate(**inputs, max_new_tokens=600, do_sample=False)   # 매번 같은 답
        raw = self.proc.batch_decode(gen[:, inputs.input_ids.shape[1]:], skip_special_tokens=True)[0]
        del inputs, gen
        torch.cuda.empty_cache()   # 판독 중 쓴 작업 메모리(약 0.7GB)를 돌려줘야 다음 사진 자르기가 GPU에 들어간다
        parsed = parse_json(raw)
        phones = [str(p) for p in parsed.get("phones") or []]
        text = str(parsed.get("all_text") or ("" if parsed else raw))
        # 번호 목록도 텍스트에 붙인다: 앱은 텍스트에서 번호를 찾는다 (한 판독 안의 중복은 앱이 1번으로 센다)
        return {"engine": self.name, "text": "\n".join([text, *phones]).strip(),
                "business_name": str(parsed.get("business_name") or "").strip()}


def parse_json(raw: str) -> dict:
    """모델 답에서 JSON 부분만 꺼낸다. 형식이 깨졌으면 빈 dict."""
    m = re.search(r"\{.*\}", raw, re.S)
    try:
        val = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        return {}
    return val if isinstance(val, dict) else {}


class PaddleReader:
    """GPU판 paddle(paddlepaddle-gpu, .venv_paddlegpu 환경)로 읽는다.

    GPU는 Qwen과 '시간을 나눠' 쓴다: 서버가 사진 한 장씩(gpu_lock) 자르기 -> Qwen -> Paddle 순서로 돌리고,
    Qwen이 끝나며 작업 메모리를 비우면 남는 약 0.9GB에 Paddle이 들어간다.
    실측(실사진 15장): CPU 22.6초 -> GPU 1.8초/장, 번호 판독 결과는 같음 (experiments/vision_eval README)."""
    name = "paddle"
    # 글자 위치 찾기 입력의 긴 변 상한. 기본값(제한 없음)은 빈자리가 0.6GB까지 줄어 아슬아슬했고,
    # 1280이면 Paddle 최대 사용량 1.68GB로 여유가 생기면서 정확도는 같았다 (실측).
    GPU_DET_SIDE = 1280

    def __init__(self):
        import paddle
        from paddleocr import PaddleOCR
        if not paddle.device.is_compiled_with_cuda():
            raise RuntimeError("GPU판 paddle 이 아닙니다. .venv_paddlegpu 환경으로 판독 서버를 실행하세요.")
        self._paddle = paddle
        self.ocr = PaddleOCR(lang="korean", use_doc_orientation_classify=False, use_doc_unwarping=False,
                             use_textline_orientation=False, device="gpu:0",
                             text_det_limit_side_len=self.GPU_DET_SIDE, text_det_limit_type="max")

    def read(self, img: Image.Image) -> dict:
        try:
            res = self.ocr.predict(np.array(img)[:, :, ::-1])   # Paddle 은 BGR 배열
        finally:
            # paddle이 쥔 빈 GPU 메모리를 돌려줘야 다음 사진의 자르기·Qwen이 들어간다
            self._paddle.device.cuda.empty_cache()
        return {"engine": self.name, "text": "\n".join(res[0]["rec_texts"]) if res else ""}


READERS = {"qwen": QwenReader, "paddle": PaddleReader}
