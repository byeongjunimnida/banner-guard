"""판독 서버: 사진 한 장 -> 현수막 잘라 펴기 -> 엔진별 판독 결과.

앱(Python 3.15)에는 torch·paddle 설치 파일이 없어, 모델은 이 서버(Python 3.13 + GPU)에서 돌리고
앱은 HTTP로 사진을 보내 결과만 받는다. 신뢰도 계산·번호 정규화·업체 연결은 앱이 한다.

실행 (banner_guard 폴더에서):
  experiments\\vision_eval\\.venv_paddlegpu\\Scripts\\python -m uvicorn vision_server.server:app --host 127.0.0.1 --port 8100

  .venv_paddlegpu : torch + paddlepaddle-gpu 환경 (NVIDIA GPU 필요, 장당 약 36초)

  --host 127.0.0.1 : 같은 PC에서만 접속 가능 (신고 사진을 외부에 열지 않는다)
  BG_VISION_ENGINES=qwen,paddle : 쓸 엔진 (기본 둘 다). 'qwen' 만 주면 메모리·시간이 준다.

API
  GET  /health -> {"ok": true, "engines": [...]}
  POST /read   (multipart: image) ->
       {"crop": {"found", "score", "seconds"},
        "reads": [{"engine", "text", "seconds", ("business_name"), ("error")}], "seconds"}
"""
import io
import logging
import os
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, HTTPException, UploadFile
from PIL import Image, ImageOps, UnidentifiedImageError

from .engines import READERS, BannerCropper

log = logging.getLogger("vision_server")
MAX_UPLOAD_BYTES = 25 * 1024 * 1024        # 휴대폰 원본 사진(보통 3~10MB)보다 넉넉하게
ENGINE_NAMES = [e.strip() for e in os.environ.get("BG_VISION_ENGINES", "qwen,paddle").split(",") if e.strip()]

models: dict = {}
# GPU 1장을 여러 요청이 동시에 쓰면 메모리가 넘친다 -> 한 번에 한 장씩 처리
gpu_lock = threading.Lock()


@asynccontextmanager
async def lifespan(app: FastAPI):
    unknown = set(ENGINE_NAMES) - set(READERS)
    if unknown or not ENGINE_NAMES:
        raise RuntimeError(f"BG_VISION_ENGINES 확인: {ENGINE_NAMES} (가능: {list(READERS)})")
    t = time.time()
    models["cropper"] = BannerCropper()
    models["readers"] = [READERS[name]() for name in ENGINE_NAMES]   # 모델을 한 번만 올려 두고 재사용
    log.warning("판독 서버 준비 완료: %s (%.0f초)", ENGINE_NAMES, time.time() - t)
    yield
    models.clear()


app = FastAPI(title="현수막 판독 서버", lifespan=lifespan)


@app.get("/health")
def health():
    return {"ok": True, "engines": ENGINE_NAMES}


def _safe_read(reader, img) -> dict:
    """엔진 하나가 실패해도 나머지 결과는 돌려준다 (앱이 남은 판독으로 판단)."""
    t = time.time()
    try:
        out = reader.read(img)
    except Exception as e:  # noqa: BLE001 - 모델 내부 오류 종류가 다양하다
        log.exception("%s 판독 실패", reader.name)
        out = {"engine": reader.name, "text": "", "error": f"{type(e).__name__}: {e}"[:300]}
    return out | {"seconds": round(time.time() - t, 1)}


@app.post("/read")
def read(image: UploadFile = File(...)):
    # def(비동기 아님) 엔드포인트: FastAPI가 별도 스레드에서 돌려, 판독 중에도 /health 는 응답한다
    data = image.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "사진이 너무 큽니다.")
    try:
        full = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")   # 휴대폰 세로 사진 회전
    except (UnidentifiedImageError, OSError):
        raise HTTPException(400, "이미지를 읽을 수 없습니다.")

    with gpu_lock:
        t = time.time()
        img, crop = models["cropper"].crop(full)
        crop["seconds"] = round(time.time() - t, 1)
        # 엔진은 차례로 돌린다. Paddle은 Qwen이 비운 GPU 메모리를 이어받아 쓰므로 동시에 돌릴 수 없다.
        reads = [_safe_read(r, img) for r in models["readers"]]
        return {"crop": crop, "reads": reads, "seconds": round(time.time() - t, 1)}
