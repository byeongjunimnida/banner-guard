"""거리·이미지·문구 유사도 계산.

제안서는 CLIP 임베딩을 예시로 들었지만, 현재 환경(Python 3.15)에는 torch 휠이 없어
고전 컴퓨터비전 기법(OpenCV ORB)으로 시작한다. 함수 시그니처(이미지 경로 -> 특징,
특징 2개 -> 0~1 점수)를 유지하면 나중에 image_features / image_similarity 만 교체하면 된다.
"""
import io
import math
import re
from difflib import SequenceMatcher
from functools import lru_cache

import cv2
import numpy as np
from PIL import Image, ImageOps

EARTH_RADIUS_M = 6_371_000


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """두 위경도 사이의 지표면 거리(m). PostGIS 대신 SQLite + 이 함수로 처리한다."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


# ---------------------------------------------------------------- 이미지
# 같은 현수막이라도 신고자마다 거리·각도·구도가 달라 사진 속 위치와 크기가 바뀐다.
# 그래서 사진 전체를 통째로 비교하는 방식(dHash, 색 히스토그램)은 합성 데이터에서도
# 같은 현장/다른 현장을 가르지 못했다 (scripts/evaluate.py 측정).
# ORB 특징점 매칭 + RANSAC 기하 검증은 '같은 평면 물체가 다른 위치·크기·각도로 찍혔는가'를
# 직접 확인하므로 이 문제에 맞는 고전 기법이다.
ORB_FEATURES = 3000       # 실사진 비교(20장): 1000개/800px보다 3000개/1200px의 분리도가 가장 좋았다
ORB_MAX_SIDE = 1200
ORB_RATIO = 0.75          # Lowe 비율 테스트: 1등 매칭이 2등보다 확실히 가까울 때만 채택
# 기하적으로 일관된 매칭점이 이만큼이면 유사도 1.0.
# 실사진 20장(scripts/evaluate_real.py) 측정: 같은 디자인 최소 42개, 다른 디자인 최대 27개.
# 58로 두면 중복 판정 기준 0.62 ≈ 인라이어 36개가 되어 두 값 사이에 놓인다.
# (처음엔 합성 데이터에 맞춰 200으로 두었는데, 실사진 같은 디자인 쌍이 17쌍 중 1쌍만 기준을 넘었다.)
# 표본이 20장뿐이라 여유가 크지 않다. 실사진이 늘면 다시 측정할 것.
ORB_FULL_INLIERS = 58
# 일치점이 '얼마나 넓게' 퍼져 있는가. 개수만 보면, 다른 현수막이라도 같은 글꼴의 글자 한 덩어리처럼
# 작은 영역에서 일치점이 수십~백 개 나올 수 있다 (합성: 다른 업체 104개가 130x40px 안에 몰림 -> 점수 1.0 동점).
# 그래서 일치점이 들어간 격자 칸(ORB_CELL_PX) 수도 함께 본다.
# 측정 (40px 칸): 실사진 같은 디자인 최소 13칸 / 다른 디자인 최대 8칸, 합성 같은 39칸 / 다른 11칸.
# 19칸이면 1.0 -> 실사진 같은 디자인 최소 0.68, 합성 다른 디자인 최대 0.58 (중복 판정 기준 0.62 사이).
ORB_CELL_PX = 40
ORB_FULL_CELLS = 19


def _read_gray(path: str) -> np.ndarray:
    # cv2.imread 는 Windows 에서 한글 경로를 못 연다 -> 바이트로 읽어 디코딩
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im).convert("L")
        im.thumbnail((ORB_MAX_SIDE, ORB_MAX_SIDE))
        return np.asarray(im)


def image_features(path: str) -> bytes:
    """ORB 특징점 좌표와 설명자를 바이트로 직렬화해 DB(BLOB)에 저장한다."""
    orb = cv2.ORB_create(ORB_FEATURES)
    kps, des = orb.detectAndCompute(_read_gray(path), None)
    pts = np.float32([k.pt for k in kps]).reshape(-1, 2)
    des = des if des is not None else np.zeros((0, 32), np.uint8)
    buf = io.BytesIO()
    np.savez(buf, pts=pts, des=des)
    return buf.getvalue()


@lru_cache(maxsize=4096)
def _load_features(blob: bytes) -> tuple[np.ndarray, np.ndarray]:
    data = np.load(io.BytesIO(blob))
    return data["pts"], data["des"]


def _cells(pts: np.ndarray) -> int:
    return len({tuple(c) for c in (pts // ORB_CELL_PX).astype(int)})


def image_similarity(f1: bytes | None, f2: bytes | None) -> float:
    """두 사진에 같은 현수막이 있을 가능성(0~1).
    = min(인라이어 수 / ORB_FULL_INLIERS, 인라이어가 퍼진 격자 칸 수 / ORB_FULL_CELLS)
    많이 일치하고(개수) 현수막 전체에 걸쳐 일치해야(퍼짐) 높은 점수가 나온다."""
    if not f1 or not f2:
        return 0.0
    (p1, d1), (p2, d2) = _load_features(bytes(f1)), _load_features(bytes(f2))
    if len(d1) < 8 or len(d2) < 8:
        return 0.0
    knn = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(d1, d2, k=2)
    good = [m[0] for m in knn if len(m) == 2 and m[0].distance < ORB_RATIO * m[1].distance]
    if len(good) < 8:
        return 0.0
    src = p1[[m.queryIdx for m in good]]
    dst = p2[[m.trainIdx for m in good]]
    # 현수막은 평면이므로 같은 현수막이면 매칭점들이 하나의 호모그래피(원근 변환)를 따른다.
    _, mask = cv2.findHomography(src, dst, cv2.RANSAC, 5.0)
    if mask is None:
        return 0.0
    keep = mask.ravel().astype(bool)
    count_score = keep.sum() / ORB_FULL_INLIERS
    # 두 사진 중 덜 퍼진 쪽 기준 (한쪽만 넓게 찍힌 경우에 속지 않도록)
    spread_score = min(_cells(src[keep]), _cells(dst[keep])) / ORB_FULL_CELLS
    return float(min(1.0, count_score, spread_score))


# ---------------------------------------------------------------- 문구
def _clean(text: str) -> str:
    """공백·기호·숫자를 지운다. 숫자(전화번호)는 별도로 비교하므로 문구 비교에서 뺀다."""
    return re.sub(r"[\s\W\d_]+", "", (text or "").lower())


def _bigrams(s: str) -> set[str]:
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else {s} if s else set()


def text_similarity(t1: str, t2: str) -> float:
    """글자 2-gram 자카드 유사도. 한국어는 띄어쓰기·OCR 오탈자에 강한 글자 단위가 낫다."""
    b1, b2 = _bigrams(_clean(t1)), _bigrams(_clean(t2))
    if not b1 or not b2:
        return 0.0
    return len(b1 & b2) / len(b1 | b2)


def name_similarity(n1: str, n2: str) -> float:
    a, b = _clean(n1), _clean(n2)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()
