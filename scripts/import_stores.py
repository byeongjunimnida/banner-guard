"""소상공인시장진흥공단 상가(상권)정보 CSV 를 DB 의 stores 표에 넣는다 (기존 내용은 모두 바꿈).

공공데이터포털에서 받은 압축 파일 안의 지역별 CSV 중 대전 파일을 쓴다 (분기마다 갱신).
처리 중 외부로 보내는 것은 없다: 파일을 한 번 DB에 넣어 두고 이 PC 안에서만 비교한다.

사용법:  python scripts/import_stores.py [CSV 경로]
         (기본: data/store_info/daejeon_202609.csv)
"""
import argparse
import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import config, db  # noqa: E402

DEFAULT_CSV = config.DATA_DIR / "store_info" / "daejeon_202609.csv"


def load_rows(path: Path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            try:
                lat, lon = float(r["위도"]), float(r["경도"])
            except (KeyError, ValueError):
                continue   # 좌표가 없는 업소는 위치 비교를 할 수 없어 뺀다
            yield (r["상가업소번호"], r["상호명"].strip(), (r.get("지점명") or "").strip(),
                   (r.get("상권업종소분류명") or "").strip(), (r.get("도로명주소") or r.get("지번주소") or "").strip(),
                   lat, lon)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv", nargs="?", default=str(DEFAULT_CSV))
    path = Path(ap.parse_args().csv)
    if not path.exists():
        sys.exit(f"CSV 가 없습니다: {path}")
    conn = db.connect(config.DB_PATH)
    with conn:
        conn.execute("DELETE FROM stores")
        conn.executemany("INSERT OR REPLACE INTO stores VALUES (?,?,?,?,?,?,?)", load_rows(path))
    n = conn.execute("SELECT COUNT(*) FROM stores").fetchone()[0]
    print(f"상가정보 {n}곳을 넣었습니다 ({path.name})")
    conn.close()


if __name__ == "__main__":
    main()
