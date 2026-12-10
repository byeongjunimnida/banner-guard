"""실사진(data/real)으로 OCR·이미지 유사도·반복 위반 연결을 측정한다.

사진에 위치·시각(EXIF)이 없으므로 중복 신고 묶음(위치 기반)은 여기서 재지 않는다.
대신 각 사진을 서로 멀리 떨어진 별도 현장으로 넣고 다음을 잰다.
  1. 전화번호 판독: 정답 번호를 맞힌 사진 수 / 틀린 번호를 낸 사진 수
  2. 이미지 유사도: 같은 디자인 쌍 vs 다른 디자인 쌍의 점수 분포 (중복 묶음 판단의 근거)
  3. 반복 위반 연결: 자동 연결만 했을 때, 대기열을 정답대로 처리했을 때의 쌍 단위 정밀도·재현율

사용법:  python scripts/evaluate_real.py
"""
import argparse
import csv
import sys
import tempfile
import time
from datetime import datetime
from itertools import combinations
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from app import config, db, ocr, pipeline  # noqa: E402
from app.phone import format_phone, normalize_phone  # noqa: E402
from app.similarity import image_features, image_similarity  # noqa: E402
from evaluate import pairs, prf, print_officer_stats, simulate_officer  # noqa: E402

REAL = ROOT / "data" / "real"


def exif_time(path: str) -> str | None:
    """사진의 촬영 시각(EXIF DateTimeOriginal). 없으면 None."""
    with Image.open(path) as im:
        value = im.getexif().get_ifd(0x8769).get(36867)
    return datetime.strptime(value, "%Y:%m:%d %H:%M:%S").isoformat() if value else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(REAL), help="images/ 폴더와 labels.csv 가 있는 폴더")
    real = Path(ap.parse_args().dir)
    # 1차 범위는 현수막만. labels.csv 의 전단지·벽보 행은 나중을 위해 남겨 두고 여기서는 뺀다.
    labels = [r for r in csv.DictReader((real / "labels.csv").open(encoding="utf-8-sig"))
              if r["ad_type"] in config.SUPPORTED_AD_TYPES]
    print(f"{real.name}: 현수막 사진 {len(labels)}장으로 측정\n")
    paths = {r["image_file"]: str(real / "images" / r["image_file"]) for r in labels}

    # ---------------------------------------------------------------- 1. OCR
    t = time.time()
    results = ocr.run_ocr_batch(list(paths.values()))
    elapsed = time.time() - t
    print(f"OCR 엔진: {ocr.engine_name()}  ({elapsed:.0f}초, 장당 {elapsed / len(paths):.1f}초)\n")
    print(f"{'사진':<7}{'정답':<15}{'판독':<30}{'신뢰도':<6}결과")
    hit = wrong = has_phone = auto_ok = 0
    for r in labels:
        res = results[paths[r["image_file"]]]
        truth = normalize_phone(r["true_phone"]) if r["true_phone"] else None
        has_phone += truth is not None
        got = set(res.phones)
        if truth and truth in got:
            verdict = "정답"; hit += 1
            auto_ok += res.confidence >= config.OCR_TRUST_THRESHOLD
        elif got:
            verdict = "오판독"; wrong += 1
        else:
            verdict = "못 읽음" if truth else "(번호 없음)"
        print(f"{r['image_file']:<7}{r['true_phone'] or '-':<15}{', '.join(map(format_phone, got)) or '-':<30}"
              f"{res.confidence:<6}{verdict}")
    print(f"\n번호가 있는 사진 {has_phone}장 중 정답 판독 {hit}장 (자동 연결 가능 신뢰도 {auto_ok}장), 오판독 {wrong}장\n")

    # ---------------------------------------------------------------- 2. 이미지 유사도
    feats = {k: image_features(p) for k, p in paths.items()}
    same, diff = [], []
    for a, b in combinations(labels, 2):
        s = image_similarity(feats[a["image_file"]], feats[b["image_file"]])
        (same if a["true_design"] == b["true_design"] else diff).append((s, a["image_file"], b["image_file"]))
    same.sort(); diff.sort(reverse=True)
    print("이미지 유사도 (ORB 인라이어 기반, 0~1)")
    print(f"  같은 디자인 {len(same)}쌍: 최소 {same[0][0]:.2f}  중앙값 {same[len(same) // 2][0]:.2f}")
    print(f"  다른 디자인 {len(diff)}쌍: 최대 {diff[0][0]:.2f}")
    print(f"  같은 디자인인데 점수 낮은 쌍: {[(f'{s:.2f}', a, b) for s, a, b in same[:5]]}")
    print(f"  다른 디자인인데 점수 높은 쌍: {[(f'{s:.2f}', a, b) for s, a, b in diff[:3]]}")
    thr = config.DUP_SIM_THRESHOLD
    print(f"  중복 판정 기준({thr}) 이상: 같은 디자인 {sum(s >= thr for s, *_ in same)}/{len(same)}, "
          f"다른 디자인 {sum(s >= thr for s, *_ in diff)}/{len(diff)}\n")

    # ---------------------------------------------------------------- 3. 반복 위반 연결
    with tempfile.TemporaryDirectory() as tmp:
        conn = db.connect(Path(tmp) / "real.db")
        case_truth = {}
        for i, r in enumerate(labels):
            # 위치가 없으므로 사진마다 약 2km씩 떨어진 대전 안의 가상 위치를 준다 (중복 묶음이 일어나지 않게).
            # 시각은 EXIF 촬영 시각이 있으면 그것을, 없으면 하루 간격 가상 시각을 쓴다.
            when = exif_time(paths[r["image_file"]]) or f"2026-11-{i + 1:02d}T21:00"
            res = pipeline.ingest_report(conn, paths[r["image_file"]], 36.22 + 0.02 * i, 127.38,
                                         when, r["ad_type"],
                                         ocr_result=results[paths[r["image_file"]]])
            case_truth[res["case_id"]] = r["true_advertiser"]
        linked = lambda: {c["id"]: pipeline.resolve_violator(conn, c["violator_id"])
                          for c in conn.execute("SELECT id, violator_id FROM site_cases")}
        base = prf(pairs(linked()), pairs(case_truth))
        auto_unlinked = conn.execute("SELECT COUNT(*) FROM site_cases WHERE violator_id IS NULL").fetchone()[0]
        not_in_queue = conn.execute("""SELECT COUNT(*) FROM site_cases c WHERE violator_id IS NULL AND NOT EXISTS
                                       (SELECT 1 FROM link_candidates l WHERE l.case_id=c.id AND l.status='pending'
                                          AND l.reason='unidentified')""").fetchone()[0]
        true_phone = {r["true_advertiser"]: r["true_phone"] for r in labels}
        officer = simulate_officer(conn, case_truth, phone_of=lambda a: true_phone[a], name_of=lambda a: a)
        full = prf(pairs(linked()), pairs(case_truth))
        conn.close()
    print("반복 위반 연결 (정비 대상 쌍 단위)")
    print(f"  자동 연결만     정밀도 {base[0]:.3f}  재현율 {base[1]:.3f}  "
          f"(업체 미확인 {auto_unlinked}건, 그중 대기열에 없는 건 {not_in_queue}건)")
    print(f"  +대기열 처리    정밀도 {full[0]:.3f}  재현율 {full[1]:.3f}")
    print_officer_stats(officer)


if __name__ == "__main__":
    main()
