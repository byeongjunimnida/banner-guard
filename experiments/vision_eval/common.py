"""실험 공통: 사진 목록, 정답, 결과 저장 위치.

정답은 앱과 같은 data/real_daejeon2/labels.csv 를 쓴다.
글자 판독 비교에는 광고물 종류가 상관없으므로 범위 밖인 벽보(차카)도 포함한다 -> 15장.
"""
import csv
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent                      # banner_guard/
DATA = ROOT / "data" / "real_daejeon2"
IMAGES = DATA / "images"
OUT = HERE / "out"
CROPS = OUT / "crops"                          # 잘라서 편 사진 (crop_deskew.py 결과)
RESULTS = OUT / "results"                      # 엔진별 판독 결과 JSON
VARIANTS = {"orig": IMAGES, "crop": CROPS}


def labels() -> list[dict]:
    with open(DATA / "labels.csv", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def image_paths(variant: str) -> dict[str, Path]:
    """사진 이름 -> 경로. crop 변형은 잘라 낸 사진이 있는 것만."""
    base = VARIANTS[variant]
    out = {}
    for row in labels():
        p = base / row["image_file"]
        if p.exists():
            out[row["image_file"]] = p
    return out


def load_rgb(path: Path, side: int = 2000):
    """판독 입력을 엔진마다 똑같이 맞춘다: EXIF 회전 적용, 긴 변 side 이하 (앱 OCR 기준과 같음)."""
    from PIL import Image, ImageOps
    im = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    im.thumbnail((side, side))
    return im


def save_result(engine: str, variant: str, data: dict) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    p = RESULTS / f"{engine}__{variant}.json"
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return p
