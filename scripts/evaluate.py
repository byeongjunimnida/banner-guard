"""제안서 '평가 지표'를 합성 데이터로 측정한다.

1. 중복 신고 묶음 정확도  : 신고 쌍 단위 정밀도·재현율 (같은 현장인가)
2. 처리 건수 감소율       : 1 - 정비 대상 수 / 신고 수
3. 전화번호 추출 정확도   : 정규화 후 정답 번호와 완전 일치하는 비율
4. 반복 위반 연결 정확도  : 정비 대상 쌍 단위 정밀도·재현율 (같은 광고주인가)
   - 기준선: 전화번호 자동 연결만 한 상태
   - +유사도: 확인 대기열을 '정답을 아는 담당자'가 처리한 뒤 상태 (승인/반려 시뮬레이션)
5. 확인 대기열 품질       : 대기열 후보 중 실제로 맞는 제안의 비율 (담당자 부담 지표)

사용법:  python scripts/evaluate.py [--csv data/synthetic/reports.csv]
"""
import argparse
import csv
import sys
import tempfile
from collections import Counter
from itertools import combinations
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import config, db, pipeline  # noqa: E402
from app.phone import normalize_phone  # noqa: E402
from import_csv import import_csv  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from generate_synthetic import ADVERTISERS  # noqa: E402


def prf(pred: set, true: set) -> tuple[float, float]:
    tp = len(pred & true)
    precision = tp / len(pred) if pred else 1.0
    recall = tp / len(true) if true else 1.0
    return round(precision, 3), round(recall, 3)


def pairs(groups: dict) -> set:
    """{항목: 그룹} -> 같은 그룹에 속한 항목 쌍 집합"""
    by = {}
    for item, g in groups.items():
        if g is not None:
            by.setdefault(g, []).append(item)
    return {tuple(sorted(p)) for items in by.values() for p in combinations(items, 2)}


def case_truth(conn, report_truth: dict) -> dict:
    """정비 대상의 정답 광고주 = 소속 신고들의 다수결"""
    votes = {}
    for r in conn.execute("SELECT id, case_id FROM reports"):
        votes.setdefault(r["case_id"], Counter())[report_truth[r["id"]]["true_advertiser"]] += 1
    return {cid: c.most_common(1)[0][0] for cid, c in votes.items()}


def violator_truth(conn, ctruth: dict) -> dict:
    votes = {}
    for c in conn.execute("SELECT id, violator_id FROM site_cases WHERE violator_id IS NOT NULL"):
        votes.setdefault(pipeline.resolve_violator(conn, c["violator_id"]), Counter())[ctruth[c["id"]]] += 1
    return {vid: c.most_common(1)[0][0] for vid, c in votes.items()}


def linking_scores(conn, ctruth: dict) -> tuple[float, float]:
    pred = {c["id"]: pipeline.resolve_violator(conn, c["violator_id"])
            for c in conn.execute("SELECT id, violator_id FROM site_cases")}
    return prf(pairs(pred), pairs(ctruth))


def simulate_officer(conn, ctruth: dict, phone_of, name_of) -> dict:
    """정답을 아는 담당자가 확인 대기열을 처리한다.

    업체 미확인 정비 대상: 후보를 점수순으로 보며 맞으면 확정, 틀리면 '아님'.
      맞는 후보가 없으면 직접 처리한다 (기존 업체 선택 > 사진의 번호 입력 > 새 업체 등록).
      '업체 미확인' 표시는 반려할 수 없으므로 모든 정비 대상이 결국 업체를 갖는다.
    같은 업체 여부 후보: 맞으면 합치기, 아니면 반려.
    """
    st = {"by_reason": {}, "cases": 0, "existed": 0, "top1": 0, "listed": 0, "manual": 0}
    resolve = lambda v: pipeline.resolve_violator(conn, v)

    def judge(cand, ok):
        s = st["by_reason"].setdefault(cand["reason"], [0, 0])
        s[0] += ok
        s[1] += 1

    while True:
        row = conn.execute("""SELECT case_id FROM link_candidates WHERE status='pending' AND purpose='identify'
                              ORDER BY case_id LIMIT 1""").fetchone()
        if row is None:
            break
        cid, adv = row["case_id"], ctruth[row["case_id"]]
        true_vids = {v for v, a in violator_truth(conn, ctruth).items() if a == adv}
        cands = conn.execute("""SELECT * FROM link_candidates WHERE case_id=? AND status='pending'
                                AND purpose='identify' AND reason!='unidentified' ORDER BY score DESC, id""",
                             (cid,)).fetchall()
        st["cases"] += 1
        st["existed"] += bool(true_vids)
        st["top1"] += bool(cands) and resolve(cands[0]["violator_id"]) in true_vids
        st["listed"] += any(resolve(c["violator_id"]) in true_vids for c in cands)
        done = False
        for c in cands:
            ok = resolve(c["violator_id"]) in true_vids
            judge(c, ok)
            if ok:
                pipeline.approve_candidate(conn, c["id"])
                done = True
                break
            pipeline.reject_candidate(conn, c["id"])
        if not done:
            anchor = conn.execute("""SELECT id FROM link_candidates WHERE case_id=? AND status='pending'
                                     AND purpose='identify' ORDER BY id LIMIT 1""", (cid,)).fetchone()
            st["manual"] += 1
            if true_vids:
                pipeline.approve_candidate(conn, anchor["id"], violator_id=min(true_vids))
            elif phone_of(adv):
                pipeline.approve_candidate(conn, anchor["id"], phone=phone_of(adv))
            else:
                pipeline.approve_candidate(conn, anchor["id"], new_business_name=name_of(adv))

    while (c := conn.execute("""SELECT * FROM link_candidates WHERE status='pending' AND purpose='merge'
                                ORDER BY id LIMIT 1""").fetchone()):
        ok = violator_truth(conn, ctruth).get(resolve(c["violator_id"])) == ctruth[c["case_id"]]
        judge(c, ok)
        (pipeline.approve_candidate if ok else pipeline.reject_candidate)(conn, c["id"])
    st["unlinked"] = conn.execute("SELECT COUNT(*) FROM site_cases WHERE violator_id IS NULL").fetchone()[0]
    return st


REASON_NAMES = {"low_ocr": "판독 번호 일치(저신뢰)", "similar_name": "업체명 유사", "similar_design": "디자인 유사",
                "nearby_location": "과거 게시 지점 부근"}


def print_officer_stats(st: dict) -> None:
    print(f"    업체 미확인 현장 {st['cases']}건 (정답 업체가 이미 등록돼 있던 건 {st['existed']}건)")
    print(f"      그중 1순위 후보가 정답 {st['top1']}건, 후보 목록 안에 정답 {st['listed']}건, "
          f"담당자가 직접 지정 {st['manual']}건")
    detail = ", ".join(f"{REASON_NAMES.get(k, k)} {g}/{t}" for k, (g, t) in st["by_reason"].items()) or "없음"
    print(f"    후보 사유별 (맞는 제안/전체): {detail}")
    print(f"    처리 후에도 업체 미확인으로 남은 정비 대상: {st['unlinked']}건")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default=str(config.BASE_DIR / "data" / "synthetic" / "reports.csv"))
    args = ap.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        conn = db.connect(Path(tmp) / "eval.db")
        results = import_csv(conn, Path(args.csv))
        truth = {res["report_id"]: {k: int(row[k]) for k in ("true_site", "true_advertiser")}
                 for row, res in results}

        # 1~2. 중복 묶음
        pred_case = {rid: conn.execute("SELECT case_id FROM reports WHERE id=?", (rid,)).fetchone()[0] for rid in truth}
        p, r = prf(pairs(pred_case), pairs({k: v["true_site"] for k, v in truth.items()}))
        n_reports, n_cases = len(truth), len(set(pred_case.values()))
        n_sites = len({v["true_site"] for v in truth.values()})

        # 3. 전화번호 추출
        all_true = {normalize_phone(p) for a in ADVERTISERS for p in a[2]}
        correct = trusted = trusted_correct = 0
        for row, res in results:
            true_phones = {normalize_phone(p) for p in ADVERTISERS[int(row["true_advertiser"])][2]}
            ok = bool(set(res["phones"]) & true_phones) and set(res["phones"]) <= all_true
            correct += ok
            if float(row["ocr_confidence"] or 0) >= config.OCR_TRUST_THRESHOLD:
                trusted += 1
                trusted_correct += ok

        # 4. 기준선 (번호 자동 연결만)
        ctruth = case_truth(conn, truth)
        base_p, base_r = linking_scores(conn, ctruth)

        # 5. 정답을 아는 담당자가 대기열 처리
        officer = simulate_officer(conn, ctruth, phone_of=lambda a: ADVERTISERS[a][2][0],
                                   name_of=lambda a: ADVERTISERS[a][0])
        full_p, full_r = linking_scores(conn, ctruth)
        conn.close()

    print("=" * 60)
    print(f"신고 {n_reports}건 / 실제 현장 {n_sites}곳 / 예측 정비 대상 {n_cases}건")
    print(f"[1] 중복 신고 묶음      정밀도 {p:.3f}  재현율 {r:.3f}")
    print(f"[2] 처리 건수 감소율    {1 - n_cases / n_reports:.1%}  (이상치 {1 - n_sites / n_reports:.1%})")
    print(f"[3] 전화번호 추출 일치율 전체 {correct / n_reports:.1%}  /  신뢰도≥{config.OCR_TRUST_THRESHOLD} 인 건 "
          f"{trusted_correct / max(trusted, 1):.1%}")
    print(f"[4] 반복 위반 연결      기준선(번호만)  정밀도 {base_p:.3f}  재현율 {base_r:.3f}")
    print(f"                        +대기열 처리    정밀도 {full_p:.3f}  재현율 {full_r:.3f}  "
          f"(재현율 +{full_r - base_r:.3f})")
    print("[5] 확인 대기열")
    print_officer_stats(officer)
    print("=" * 60)


if __name__ == "__main__":
    main()
