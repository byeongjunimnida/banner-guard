"""1단계: 현수막 찾기(Grounding DINO) -> 외곽선 따기(SAM) -> 꼭짓점 4개로 정면 보정(OpenCV).

흐름
  1) Grounding DINO 에 "banner. poster." 라는 글을 주면 학습 없이 해당 물체 상자를 찾는다.
     가장 점수가 높은 상자 1개를 이 사진의 신고 대상으로 본다 (신고 사진은 대상이 가운데 크게 찍힘).
  2) SAM 에 그 상자를 주면 상자 안 물체의 픽셀 단위 마스크를 돌려준다.
  3) 마스크 외곽선을 다각형으로 단순화해 꼭짓점 4개를 구하고, 원근 변환(homography)으로
     정면에서 본 직사각형으로 편다. 4개를 못 구하면 회전 사각형(minAreaRect)으로 대신한다.
결과: out/crops/<사진>.jpg (판독용), out/debug/<사진>.jpg (상자·꼭짓점 표시, 사람이 확인용)
"""
import time

import cv2
import numpy as np
import torch
from PIL import Image, ImageOps
from transformers import (AutoModelForZeroShotObjectDetection, AutoProcessor, SamModel, SamProcessor)

from common import CROPS, OUT, image_paths

DINO_ID = "IDEA-Research/grounding-dino-tiny"
SAM_ID = "facebook/sam-vit-base"
PROMPT = "banner. poster."
WORK_SIDE = 1600        # 찾기·마스크는 축소본으로 (속도). 펴기는 원본 해상도에서.
OUT_SIDE = 2000         # 판독용 결과 긴 변 (앱 OCR 기준 크기와 같게)
DEV = "cuda" if torch.cuda.is_available() else "cpu"


def detect(model, proc, img: Image.Image):
    inputs = proc(images=img, text=PROMPT, return_tensors="pt").to(DEV)
    with torch.no_grad():
        out = model(**inputs)
    res = proc.post_process_grounded_object_detection(
        out, inputs.input_ids, threshold=0.25, text_threshold=0.2, target_sizes=[img.size[::-1]])[0]
    if len(res["scores"]) == 0:
        return None, 0.0
    i = int(res["scores"].argmax())
    return [float(v) for v in res["boxes"][i]], float(res["scores"][i])


def segment(model, proc, img: Image.Image, box) -> np.ndarray:
    inputs = proc(img, input_boxes=[[box]], return_tensors="pt").to(DEV)
    with torch.no_grad():
        out = model(**inputs)
    masks = proc.image_processor.post_process_masks(
        out.pred_masks.cpu(), inputs["original_sizes"].cpu(), inputs["reshaped_input_sizes"].cpu())[0][0]
    best = int(out.iou_scores[0, 0].argmax())          # SAM은 후보 마스크 3개를 준다 -> 예측 품질이 가장 높은 것
    return masks[best].numpy().astype(np.uint8)


def quad_from_mask(mask: np.ndarray) -> tuple[np.ndarray, str]:
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    hull = cv2.convexHull(max(cnts, key=cv2.contourArea))
    peri = cv2.arcLength(hull, True)
    for eps in (0.01, 0.02, 0.03, 0.05, 0.08):
        poly = cv2.approxPolyDP(hull, eps * peri, True)
        if len(poly) == 4:
            return poly.reshape(4, 2).astype(np.float32), "poly4"
    return cv2.boxPoints(cv2.minAreaRect(hull)).astype(np.float32), "minAreaRect"


def order(pts: np.ndarray) -> np.ndarray:
    """좌상, 우상, 우하, 좌하 순서로."""
    s, d = pts.sum(1), np.diff(pts, axis=1).ravel()
    return np.array([pts[s.argmin()], pts[d.argmin()], pts[s.argmax()], pts[d.argmax()]], np.float32)


def warp(full: np.ndarray, quad: np.ndarray) -> np.ndarray:
    tl, tr, br, bl = quad
    w = int(max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl)))
    h = int(max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr)))
    k = min(1.0, OUT_SIDE / max(w, h))
    w, h = int(w * k), int(h * k)
    m = cv2.getPerspectiveTransform(quad, np.float32([[0, 0], [w, 0], [w, h], [0, h]]))
    return cv2.warpPerspective(full, m, (w, h), flags=cv2.INTER_CUBIC)


def main():
    dbg = OUT / "debug"
    CROPS.mkdir(parents=True, exist_ok=True)
    dbg.mkdir(parents=True, exist_ok=True)
    dproc = AutoProcessor.from_pretrained(DINO_ID)
    dmodel = AutoModelForZeroShotObjectDetection.from_pretrained(DINO_ID).to(DEV).eval()
    sproc = SamProcessor.from_pretrained(SAM_ID)
    smodel = SamModel.from_pretrained(SAM_ID).to(DEV).eval()

    for name, path in image_paths("orig").items():
        t = time.time()
        full = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
        small = full.copy()
        small.thumbnail((WORK_SIDE, WORK_SIDE))
        scale = full.width / small.width
        box, score = detect(dmodel, dproc, small)
        if box is None:
            print(f"{name}: 현수막 못 찾음")
            continue
        quad, how = quad_from_mask(segment(smodel, sproc, small, box))
        quad = order(quad * scale)
        full_np = np.array(full)
        out = warp(full_np, quad)
        # 저장은 PIL로: cv2.imwrite 는 Windows에서 경로에 한글이 있으면 오류 없이 저장에 실패한다
        Image.fromarray(out).save(CROPS / name, quality=95)

        vis = full_np.copy()
        x0, y0, x1, y1 = (int(v * scale) for v in box)
        cv2.rectangle(vis, (x0, y0), (x1, y1), (255, 200, 0), 12)        # 노랑: Grounding DINO 상자
        cv2.polylines(vis, [quad.astype(np.int32)], True, (0, 255, 0), 12)  # 초록: 보정에 쓴 꼭짓점 4개
        vis = cv2.resize(vis, None, fx=1000 / max(vis.shape[:2]), fy=1000 / max(vis.shape[:2]))
        Image.fromarray(vis).save(dbg / name, quality=90)
        print(f"{name}: 점수 {score:.2f}, 꼭짓점 {how}, 결과 {out.shape[1]}x{out.shape[0]}, {time.time() - t:.1f}s")


if __name__ == "__main__":
    main()
