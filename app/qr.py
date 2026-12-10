"""현수막 사진의 QR 코드 읽기 (OpenCV 내장 검출기, 이 PC 안에서만 처리).

전화번호 없이 QR만 있는 현수막이 있다 (실사진: 한별태권도). QR 내용(보통 업체 페이지 주소)은
업체를 구별하는 키로 쓴다 (pipeline: 같은 QR 주소 = 같은 업체).
QR은 오류 정정 부호가 있어 읽히면 글자 판독(OCR)처럼 틀린 값이 나오지 않는다 -> 자동 연결 근거로 쓴다.
QR 주소는 열어 보지 않는다: 내용 확인은 담당자가 직접 한다 (자동 접속은 외부 전송·악성 링크 위험).

실사진 15장 측정(2026-12-07): 3장에서 읽음 (밤 사진에 QR이 작고 비스듬해서 대부분 못 읽음).
"""
import cv2
import numpy as np
from PIL import Image, ImageOps

# 긴 변 기준으로 이 크기들로 차례로 시도한다. 원본(4000px)은 느리고, 너무 줄이면 작은 QR이 뭉개진다.
# (실사진: 2000px에서만 읽힌 사진, 3000px에서만 읽힌 사진이 각각 있었음)
_TRY_SIDES = (2000, 3000)
_detector = cv2.QRCodeDetector()


def read_qr_codes(image_path: str) -> list[str]:
    """사진 속 QR 코드 내용 목록 (중복 제거). 못 읽으면 빈 목록. 오류가 나도 신고 처리를 멈추지 않는다."""
    try:
        with Image.open(image_path) as im:
            bgr = np.array(ImageOps.exif_transpose(im).convert("RGB"))[:, :, ::-1]
    except OSError:
        return []
    h, w = bgr.shape[:2]
    for side in _TRY_SIDES:
        k = min(1.0, side / max(h, w))
        # 보간법은 LINEAR: 실사진에서 AREA(축소에 흔히 권장)가 읽은 사진을 모두 읽고 1장(223345)을 더 읽었다.
        # (AREA는 QR 칸 경계를 부드럽게 뭉개는 것으로 보임)
        img = cv2.resize(bgr, (int(w * k), int(h * k)), interpolation=cv2.INTER_LINEAR) if k < 1 else bgr
        try:
            ok, texts, _, _ = _detector.detectAndDecodeMulti(img)
        except cv2.error:
            continue
        found = list(dict.fromkeys(t.strip() for t in (texts if ok else []) if t and t.strip()))
        if found:
            return found
        if k == 1.0:
            break   # 더 키울 수 없다
    return []
