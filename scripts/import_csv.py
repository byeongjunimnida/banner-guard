"""CSV 일괄 등록 (제안서: 입력 = 사진 파일 + 위치·시각 CSV).

CSV 열: image_file, lat, lon, reported_at [, ocr_text, ocr_confidence, ad_type]
  - image_file 은 CSV 파일 기준 상대경로 또는 images/ 폴더 안의 파일명
  - ocr_text 열이 비어 있으면 OCR 엔진을 사용한다 (설치되어 있지 않으면 확인 대기열로)
  - 그 밖의 열(정답 라벨 등)은 무시한다

사용법:  python scripts/import_csv.py data/synthetic/reports.csv [--db data/banner_guard.db]
"""
import argparse
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import db, ocr, pipeline  # noqa: E402


def resolve_image(csv_path: Path, name: str) -> Path:
    for cand in (csv_path.parent / name, csv_path.parent / "images" / name):
        if cand.exists():
            return cand.resolve()
    raise FileNotFoundError(f"이미지를 찾을 수 없습니다: {name}")


def import_csv(conn, csv_path: Path) -> list[tuple[dict, dict]]:
    """(CSV 행, 처리 결과) 목록을 돌려준다. 시간순으로 넣어야 증분 처리가 현실과 같아진다."""
    with csv_path.open(encoding="utf-8-sig") as f:
        rows = sorted(csv.DictReader(f), key=lambda r: r["reported_at"])
    has_text = lambda r: r.get("ocr_text") is not None and "ocr_confidence" in r
    images = {id(r): str(resolve_image(csv_path, r["image_file"])) for r in rows}
    # OCR 결과 열이 없는 행은 한 번에 모아 판독한다
    need = [images[id(r)] for r in rows if not has_text(r)]
    ocr_results = ocr.run_ocr_batch(need) if need else {}
    if need:
        print(f"OCR 엔진({ocr.engine_name()})으로 {len(need)}장 판독 완료")
    results = []
    for row in rows:
        path = images[id(row)]
        res = pipeline.ingest_report(
            conn, path, float(row["lat"]), float(row["lon"]), row["reported_at"], row.get("ad_type") or "banner",
            row["ocr_text"] if has_text(row) else None,
            float(row["ocr_confidence"] or 0) if has_text(row) else None,
            ocr_result=ocr_results.get(path))
        results.append((row, res))
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--db", default=None)
    args = ap.parse_args()
    conn = db.connect(args.db)
    results = import_csv(conn, Path(args.csv))
    dup = sum(r["duplicate"] for _, r in results)
    print(f"등록 {len(results)}건 (기존 정비 대상에 묶인 중복 신고 {dup}건)")


if __name__ == "__main__":
    main()
