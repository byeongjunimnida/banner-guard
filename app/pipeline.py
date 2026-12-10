"""핵심 처리 흐름: 신고 등록 -> 중복 묶음 -> 주체 연결 -> 확인 대기열.

설계 원칙 (제안서 '담당자 결정 2지점'):
  1) 신뢰할 수 있는 전화번호나 QR 코드 내용(번호·웹 주소)이 같을 때만 자동으로 묶는다.
  2) 저신뢰 OCR, 업체명·디자인 유사, 과거 게시 지점 부근 같은 '추정'은 link_candidates 에
     올려 담당자가 승인해야 이력에 합친다.
  3) 업체를 정하지 못한 정비 대상은 반려할 수 없는 '업체 미확인' 표시와 함께 대기열에 남는다.
     업체 파악이 빠지는 일은 자동 판정이 아니라 이 절차로 막는다.

처리는 '증분' 방식이다. 새 신고가 들어올 때마다 기존 데이터와만 비교하므로
전체를 다시 계산하지 않고, 담당자가 내린 승인·반려 결정도 그대로 유지된다.
"""
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from . import config
from .ocr import OcrResult, run_ocr
from .phone import extract_business_name, extract_phones, extract_urls, link_key, normalize_phone
from .qr import read_qr_codes
from .similarity import (haversine_m, image_features, image_similarity,
                         name_similarity, text_similarity)
from .violations import removal_day, violation_rounds


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _log(conn, action: str, detail: str) -> None:
    conn.execute("INSERT INTO audit_log(at, action, detail) VALUES (?,?,?)", (_now(), action, detail))


def _split(s: str | None) -> list[str]:
    return [x for x in (s or "").split(",") if x]


def _is_trusted(report) -> bool:
    return (report["ocr_confidence"] or 0) >= config.OCR_TRUST_THRESHOLD


def _qr_keys(report) -> tuple[list[str], list[str]]:
    """QR 코드 내용 -> (전화번호 키, 웹 주소 키). QR은 읽히면 정확한 값이라 자동 연결에 쓴다."""
    codes = [c for c in (report["qr_codes"] or "").splitlines() if c.strip()]
    phones = [p.key for c in codes if c.lower().startswith("tel:") for p in extract_phones(c[4:])]
    links = [k for c in codes if (k := link_key(c))]
    return list(dict.fromkeys(phones)), list(dict.fromkeys(links))


def _printed_link_keys(report) -> list[str]:
    """판독 글자에서 찾은 웹 주소 키. 판독 오타가 있을 수 있고, 현수막 제작업체 주소가 섞일 수 있어
    자동 연결에는 쓰지 않고 '같은 업체 추정' 근거로만 쓴다."""
    return list(dict.fromkeys(k for u in _split(report["urls"]) if (k := link_key(u))))


# ============================================================ 위반 주체 기본 연산
def resolve_violator(conn, vid: int | None) -> int | None:
    """병합된 주체를 따라가 최종 주체 id를 돌려준다 (union-find의 find)."""
    while vid is not None:
        row = conn.execute("SELECT merged_into FROM violators WHERE id=?", (vid,)).fetchone()
        if row is None or row["merged_into"] is None:
            return vid
        vid = row["merged_into"]
    return None


def _new_violator(conn, business_name: str = "") -> int:
    cur = conn.execute("INSERT INTO violators(business_name, created_at) VALUES (?,?)",
                       (business_name, _now()))
    return cur.lastrowid


def merge_violators(conn, src: int, dst: int, reason: str) -> int:
    """src 주체의 정비 대상·번호·대기 후보를 dst 로 옮긴다 (union-find의 union)."""
    src, dst = resolve_violator(conn, src), resolve_violator(conn, dst)
    if src == dst:
        return dst
    conn.execute("UPDATE site_cases SET violator_id=? WHERE violator_id=?", (dst, src))
    conn.execute("UPDATE violator_phones SET violator_id=? WHERE violator_id=?", (dst, src))
    conn.execute("UPDATE violator_links SET violator_id=? WHERE violator_id=?", (dst, src))
    conn.execute("UPDATE link_candidates SET violator_id=? WHERE violator_id=? AND status='pending'", (dst, src))
    # 과태료 처리 기록도 옮긴다. 두 업체가 같은 주기에 각각 처리돼 있었다면 한 회차에 두 건이 되므로
    # src 쪽을 취소 표시해 '한 회차 1건'을 지킨다 (기록 자체는 남김).
    conn.execute("""UPDATE fines SET canceled_at=? WHERE violator_id=? AND canceled_at IS NULL AND removal_day IN
                    (SELECT removal_day FROM fines WHERE violator_id=? AND canceled_at IS NULL)""", (_now(), src, dst))
    conn.execute("UPDATE fines SET violator_id=? WHERE violator_id=?", (dst, src))
    conn.execute("UPDATE violators SET merged_into=? WHERE id=?", (dst, src))
    conn.execute("""UPDATE violators SET business_name=(SELECT business_name FROM violators WHERE id=?)
                    WHERE id=? AND business_name=''""", (src, dst))
    # 담당자가 확정한 이름은 합쳐져도 잃지 않는다 (남는 쪽이 아직 확정 전일 때)
    conn.execute("""UPDATE violators SET business_name=(SELECT business_name FROM violators WHERE id=?), name_confirmed=1
                    WHERE id=? AND name_confirmed=0 AND (SELECT name_confirmed FROM violators WHERE id=?)=1""",
                 (src, dst, src))
    _resolve_stale_candidates(conn)
    _log(conn, "merge", f"주체 {src} -> {dst} ({reason})")
    return dst


def set_violator_name(conn, vid: int, name: str) -> int:
    """담당자가 업체명을 확정한다. 빈 값이면 확정을 풀고 자동 선택(신고 표기의 대표 이름)으로 돌아간다.
    확정한 이름은 위반 주체·정비 대상·대시보드 화면에 공통으로 쓰인다."""
    vid = resolve_violator(conn, vid)
    if conn.execute("SELECT 1 FROM violators WHERE id=?", (vid or -1,)).fetchone() is None:
        raise ValueError(f"위반 주체 #{vid} 가 없습니다.")
    name = (name or "").strip()
    with conn:
        if name:
            conn.execute("UPDATE violators SET business_name=?, name_confirmed=1 WHERE id=?", (name, vid))
            _log(conn, "name", f"주체 {vid} 업체명 확정: {name}")
        else:
            conn.execute("UPDATE violators SET name_confirmed=0 WHERE id=?", (vid,))
            _log(conn, "name", f"주체 {vid} 업체명 확정 해제 (자동 선택으로)")
    return vid


def _resolve_stale_candidates(conn) -> None:
    """정비 대상이 이미 제안 대상 주체에 속하게 된 후보는 더 볼 필요가 없다."""
    conn.execute("""UPDATE link_candidates SET status='resolved', decided_at=?
                    WHERE status='pending' AND violator_id IS NOT NULL AND violator_id =
                          (SELECT violator_id FROM site_cases c WHERE c.id = link_candidates.case_id)""",
                 (_now(),))
    # 업체가 정해진 정비 대상의 '업체 확인용' 후보(미확인 표시 포함)는 할 일이 끝났다.
    conn.execute("""UPDATE link_candidates SET status='resolved', decided_at=?
                    WHERE status='pending' AND purpose='identify' AND
                          (SELECT violator_id FROM site_cases c WHERE c.id = link_candidates.case_id) IS NOT NULL""",
                 (_now(),))


def _key_owners(conn, table: str, col: str, keys: list[str]) -> set[int | None]:
    if not keys:
        return set()
    return {resolve_violator(conn, r["violator_id"]) for r in conn.execute(
        f"SELECT violator_id FROM {table} WHERE {col} IN ({','.join('?' * len(keys))})", keys)}


def link_case_to_phones(conn, case_id: int, phones: list[str], business_name: str, reason: str,
                        links: list[str] = ()) -> int:
    """확정된 키(전화번호, QR 웹 주소)로 정비 대상을 위반 주체에 연결한다. 키가 겹치는 주체는 모두 합친다."""
    links = list(links)
    case = conn.execute("SELECT violator_id FROM site_cases WHERE id=?", (case_id,)).fetchone()
    owners = (_key_owners(conn, "violator_phones", "phone", phones)
              | _key_owners(conn, "violator_links", "link", links))
    if case["violator_id"]:
        owners.add(resolve_violator(conn, case["violator_id"]))
    owners.discard(None)

    if owners:
        target = min(owners)  # 가장 먼저 생긴 주체를 대표로 남긴다
        for other in owners - {target}:
            merge_violators(conn, other, target, f"전화번호 일치 ({reason})")
    else:
        target = _new_violator(conn, business_name)
        _log(conn, "new_violator", f"주체 {target} 생성 ({', '.join(phones + links)})")

    for p in phones:
        conn.execute("INSERT OR IGNORE INTO violator_phones(phone, violator_id) VALUES (?,?)", (p, target))
    for k in links:
        conn.execute("INSERT OR IGNORE INTO violator_links(link, violator_id) VALUES (?,?)", (k, target))
    conn.execute("UPDATE site_cases SET violator_id=? WHERE id=?", (target, case_id))
    if business_name:
        conn.execute("UPDATE violators SET business_name=? WHERE id=? AND business_name=''", (business_name, target))
    _resolve_stale_candidates(conn)
    return target


# ============================================================ 1단계: 중복 신고 묶음
def report_similarity(a, b) -> float:
    """두 신고 사진이 같은 디자인일 가능성 (이미지 + 문구)."""
    img = image_similarity(a["image_feat"], b["image_feat"])
    if a["ocr_text"] and b["ocr_text"]:
        # 실사진 OCR 문구는 잡음이 많아, 문구가 다르게 읽혔다는 이유로 점수를 깎지 않는다 (올리기만 함).
        return max(img, 0.5 * img + 0.5 * text_similarity(a["ocr_text"], b["ocr_text"]))
    return img  # 문구가 없으면 이미지만으로 판단


def _auto_keys(report) -> tuple[list[str], list[str]]:
    """자동 연결에 쓰는 업체 키: (신뢰도 높은 판독 번호 + QR 번호, QR 웹 주소)."""
    phones = _split(report["phones"]) if _is_trusted(report) else []
    qr_phones, qr_links = _qr_keys(report)
    return list(dict.fromkeys(phones + qr_phones)), qr_links


def find_duplicate_case(conn, report) -> tuple[int | None, float]:
    """새 신고와 같은 현수막(같은 지점의 같은 업체 현수막)인 기존 정비 대상을 찾는다.

    정비 대상 = '철거할 지점 1곳'. 같은 인쇄 파일로 뽑은 현수막은 사진이 사실상 똑같아서
    (실사진: 육교 양 끝 한별태권도 2장 디자인 유사도 1.00) 사진으로는 '같은 실물'인지 알 수 없다.
    그래서 같은 현수막인지는 위치(GPS 오차 수준 DUP_RADIUS_M 안)로 정하고,
    업체 정보는 '같은 지점에 걸린 다른 업체 현수막'을 갈라내는 데만 쓴다.
      - 양쪽 모두 업체 키(번호·QR)가 있으면: 같은 업체일 때만 묶는다.
      - 한쪽이라도 키가 없으면: 디자인이 같을 때(유사도 기준 이상)만 묶는다.
    GPS 오차보다 가까이 붙은 두 장은 한 건으로 묶일 수 있다 -> 담당자가 split_report 로 나눈다."""
    t = datetime.fromisoformat(report["reported_at"])
    lo = (t - timedelta(days=config.DUP_WINDOW_DAYS)).isoformat()
    hi = (t + timedelta(days=config.DUP_WINDOW_DAYS)).isoformat()
    # 위경도 0.001도 ≈ 90~110m. 넉넉한 사각형으로 먼저 거르고 정확한 거리는 파이썬에서 계산.
    d = 0.002
    rows = conn.execute(
        """SELECT r.*, c.status AS case_status, c.closed_at, c.violator_id AS case_violator FROM reports r
           JOIN site_cases c ON c.id = r.case_id
           WHERE r.id != ? AND r.reported_at BETWEEN ? AND ?
             AND r.lat BETWEEN ? AND ? AND r.lon BETWEEN ? AND ?""",
        (report["id"], lo, hi, report["lat"] - d, report["lat"] + d, report["lon"] - d, report["lon"] + d),
    ).fetchall()

    my_phones, my_links = _auto_keys(report)
    # 이 신고의 키를 이미 가진 업체들 (키가 처음 보는 것이면 빈 집합 = 아직 없는 새 업체)
    my_owners = (_key_owners(conn, "violator_phones", "phone", my_phones)
                 | _key_owners(conn, "violator_links", "link", my_links)) - {None}
    best_case, best_score = None, 0.0
    my_cycle = removal_day(report["reported_at"])
    for r in rows:
        # 이미 회수된 현장이고 이 신고가 회수 이후에 찍혔다면 '재게시'다 -> 새 정비 대상.
        if r["case_status"] == "closed" and r["closed_at"] and report["reported_at"] > r["closed_at"]:
            continue
        # 정기 철거 주기가 다르면 그 사이에 철거됐으므로 같은 자리라도 새로 건 현수막이다.
        # (정비 대상 = 한 주기 안의 현수막 1장. 위반 회차 계산이 이 전제를 쓴다: violations.py)
        if removal_day(r["reported_at"]) != my_cycle:
            continue
        if haversine_m(report["lat"], report["lon"], r["lat"], r["lon"]) > config.DUP_RADIUS_M:
            continue
        case_vid = resolve_violator(conn, r["case_violator"])
        their_phones, their_links = _auto_keys(r)
        if (my_phones or my_links) and (their_phones or their_links or case_vid):
            # 양쪽 다 업체를 안다: 같은 업체면 같은 현수막(촬영 방향이 달라 사진이 달라도), 아니면 다른 현수막.
            same = (bool(set(my_phones) & set(their_phones)) or bool(set(my_links) & set(their_links))
                    or (case_vid is not None and case_vid in my_owners))
            score = 1.0 if same else 0.0
        else:
            score = report_similarity(report, r)   # 업체를 모르는 쪽이 있으면 디자인으로 같은 업체인지 본다
        if score >= config.DUP_SIM_THRESHOLD and score > best_score:
            best_case, best_score = r["case_id"], score
    return best_case, best_score


# ============================================================ 2단계: 확인 대기열 후보
def _pair_rejected(conn, own: int | None, target: int | None) -> bool:
    """담당자가 '주체 A와 B는 다르다'고 이미 반려했는지. 정비 대상이 새로 생겨도 다시 묻지 않는다."""
    if own is None or target is None:
        return False
    for r in conn.execute("""SELECT s.violator_id cv, l.violator_id tv FROM link_candidates l
                             JOIN site_cases s ON s.id=l.case_id WHERE l.status='rejected'"""):
        pair = {resolve_violator(conn, r["cv"]), resolve_violator(conn, r["tv"])}
        if pair == {own, target}:
            return True
    return False


def _add_candidate(conn, case_id, violator_id, reason, detail, score, purpose="merge") -> None:
    # 같은 정비 대상·같은 업체 후보가 이미 대기 중이면, 더 강한 근거가 왔을 때 내용을 갱신한다.
    # (예: 처음엔 '근처 위치'뿐이었는데 나중에 같은 디자인 현수막이 그 업체로 확정된 경우)
    pending = conn.execute("""SELECT id, score FROM link_candidates WHERE case_id=? AND status='pending'
                              AND violator_id IS ?""", (case_id, violator_id)).fetchone()
    if pending is not None:
        if score > (pending["score"] or 0):
            conn.execute("UPDATE link_candidates SET reason=?, detail=?, score=? WHERE id=?",
                         (reason, detail, round(score, 3), pending["id"]))
        return
    exists = conn.execute(
        """SELECT 1 FROM link_candidates WHERE case_id=? AND
           ((violator_id IS NULL AND ? IS NULL) OR violator_id=?) AND status IN ('pending','rejected')""",
        (case_id, violator_id, violator_id)).fetchone()
    own = conn.execute("SELECT violator_id FROM site_cases WHERE id=?", (case_id,)).fetchone()["violator_id"]
    # 같은 정비 대상에 같은 대상을 두 번 제안하지 않고(이유가 달라도), 반려된 조합은 다시 올리지 않는다.
    if exists or _pair_rejected(conn, resolve_violator(conn, own), violator_id):
        return
    conn.execute("""INSERT INTO link_candidates(case_id, violator_id, reason, purpose, detail, score, created_at)
                    VALUES (?,?,?,?,?,?,?)""",
                 (case_id, violator_id, reason, purpose, detail, round(score, 3), _now()))


# ------------------------------------------------------------ 업체 미확인 정비 대상: 근거 모으기
# 근거 종류 -> (대기열 사유 코드, 화면 표시용 이름)
EVIDENCE_REASON = {"phone": "low_ocr", "link": "same_link", "design": "similar_design", "name": "similar_name",
                   "location": "nearby_location"}


def _collect_evidence(conn, report, others) -> dict[int, dict[str, tuple[float, str]]]:
    """한 신고를 업체가 확정된 기존 신고들(others, 'vid' 열 포함)과 비교해
    업체별 근거 {근거종류: (점수 0~1, 설명)} 를 모은다. 근거마다 가장 강한 것 하나만 남긴다."""
    ev: dict[int, dict[str, tuple[float, str]]] = {}

    def put(vid, kind, score, text):
        if vid is not None and score > ev.setdefault(vid, {}).get(kind, (0, ""))[0]:
            ev[vid][kind] = (score, text)

    # 1) 번호: 자동 연결 기준엔 못 미친(저신뢰·보정) 판독 번호가 기존 업체 번호와 같다
    for p in _split(report["phones"]):
        row = conn.execute("SELECT violator_id FROM violator_phones WHERE phone=?", (p,)).fetchone()
        if row:
            put(resolve_violator(conn, row["violator_id"]), "phone", 0.9,
                f"판독 번호 {p} 일치(신뢰도 {report['ocr_confidence']:.2f})")
    # 1-2) 인쇄된 웹 주소가 기존 업체의 웹 주소(QR·인쇄)와 같다 (QR 일치는 이미 자동 연결됐으므로 여기선 인쇄 주소만)
    for k in _printed_link_keys(report):
        row = conn.execute("SELECT violator_id FROM violator_links WHERE link=?", (k,)).fetchone()
        if row:
            put(resolve_violator(conn, row["violator_id"]), "link", 0.85, f"인쇄된 웹 주소 {k} 일치")
    for r in others:
        vid = resolve_violator(conn, r["vid"])
        # 2) 디자인: 같은 현수막 디자인 (실사진 기준 같은 디자인 최소 0.72, 다른 디자인 최대 0.47)
        img = image_similarity(report["image_feat"], r["image_feat"])
        if img >= config.LINK_IMAGE_SIM:
            put(vid, "design", img, f"디자인 유사도 {img:.2f}")
        # 3) 업체명
        ns = name_similarity(report["business_name"], r["business_name"])
        if ns >= config.LINK_NAME_SIM:
            put(vid, "name", ns, f"업체명 '{report['business_name']}' ≈ '{r['business_name']}'")
        # 4) 위치: 이 업체가 전에 게시했던 지점 부근 (가까울수록 높게, 최대 NEARBY_MAX_SCORE)
        d = haversine_m(report["lat"], report["lon"], r["lat"], r["lon"])
        if d <= config.NEARBY_RADIUS_M:
            # 0m에서 NEARBY_MAX_SCORE, 반경 끝에서 그 절반
            put(vid, "location", config.NEARBY_MAX_SCORE * (1 - d / config.NEARBY_RADIUS_M / 2),
                f"과거 게시 지점에서 {d:.0f}m")
    return ev


def _combined_score(kinds: dict[str, tuple[float, str]]) -> float:
    """근거들을 하나의 점수로. 독립적인 근거가 여럿이면 올라가는 noisy-OR: 1 - Π(1 - s)."""
    miss = 1.0
    for s, _ in kinds.values():
        miss *= 1 - s
    return 1 - miss


def _propose_identifications(conn, case_id: int, ev: dict, limit: int) -> None:
    ranked = sorted(ev.items(), key=lambda kv: _combined_score(kv[1]), reverse=True)[:limit]
    for vid, kinds in ranked:
        primary = max(kinds, key=lambda k: kinds[k][0])
        detail = " · ".join(text for _, text in sorted(kinds.values(), reverse=True))
        _add_candidate(conn, case_id, vid, EVIDENCE_REASON[primary], detail, _combined_score(kinds), "identify")


def _identified_reports(conn, exclude_case: int):
    return conn.execute("""SELECT r.*, c.violator_id AS vid FROM reports r JOIN site_cases c ON c.id=r.case_id
                           WHERE c.violator_id IS NOT NULL AND r.case_id != ?""", (exclude_case,)).fetchall()


def request_identification(conn, case_id: int, report) -> None:
    """업체를 자동으로 정하지 못한 정비 대상을 확인 대기열에 반드시 올린다.

    - '업체 미확인' 표시(unidentified)는 반려할 수 없고, 업체가 정해져야만 사라진다.
      그래서 어떤 정비 대상도 업체 미확인 상태로 조용히 남지 않는다.
    - 함께 번호·디자인·업체명·위치 근거로 기존 업체 후보를 순위대로 올려,
      담당자는 대부분 '승인' 한 번으로 처리한다."""
    phones = _split(report["phones"])
    why = (f"판독 번호 {', '.join(phones)}의 신뢰도 {report['ocr_confidence']:.2f}가 자동 연결 기준 미달"
           if phones else "전화번호를 읽지 못함")
    _add_candidate(conn, case_id, None, "unidentified", why, 0, "identify")
    ev = _collect_evidence(conn, report, _identified_reports(conn, case_id))
    _propose_identifications(conn, case_id, ev, config.MAX_IDENTIFY_CANDIDATES)


def suggest_similar_violators(conn, case_id: int, report) -> None:
    """번호가 달라도 업체명·디자인이 비슷한 기존 주체를 '같은 주체 추정'으로 올린다.
    (업체가 이미 정해진 정비 대상에만 쓴다. 위치는 근거로 쓰지 않는다: 같은 지점에 여러 업체가 걸기 때문)"""
    own = conn.execute("SELECT violator_id FROM site_cases WHERE id=?", (case_id,)).fetchone()["violator_id"]
    own = resolve_violator(conn, own)
    best: dict[int, tuple[str, str, float]] = {}
    for r in _identified_reports(conn, case_id):
        vid = resolve_violator(conn, r["vid"])
        if vid == own:
            continue
        name_sim = name_similarity(report["business_name"], r["business_name"])
        txt = text_similarity(report["ocr_text"], r["ocr_text"])
        img = image_similarity(report["image_feat"], r["image_feat"])
        cand = None
        if name_sim >= config.LINK_NAME_SIM:
            cand = ("similar_name", f"업체명 '{report['business_name']}' ≈ '{r['business_name']}'", name_sim)
        elif img >= config.LINK_IMAGE_SIM:
            # 같은 디자인의 광고물. 번호를 못 읽은 사진도 이 제안으로 한 번에 연결할 수 있다.
            cand = ("similar_design", f"디자인 유사도 {img:.2f}, 문구 유사도 {txt:.2f}", img)
        if cand and (vid not in best or cand[2] > best[vid][2]):
            best[vid] = cand
    for vid, (reason, detail, score) in best.items():
        _add_candidate(conn, case_id, vid, reason, detail, score)


def suggest_unlinked_cases(conn, case_id: int) -> None:
    """반대 방향 제안: 이 정비 대상의 업체가 정해지면, 앞서 업체 미확인으로 남은 정비 대상들을
    이 정비 대상의 신고와 비교해 후보를 추가한다. (신고가 들어온 순서와 무관하게 연결되도록)"""
    mine = conn.execute("""SELECT r.*, c.violator_id AS vid FROM reports r JOIN site_cases c ON c.id=r.case_id
                           WHERE r.case_id=?""", (case_id,)).fetchall()
    unlinked = conn.execute("""SELECT r.* FROM reports r JOIN site_cases c ON c.id=r.case_id
                               WHERE c.violator_id IS NULL""").fetchall()
    for r in unlinked:
        ev = _collect_evidence(conn, r, mine)
        _propose_identifications(conn, r["case_id"], ev, config.MAX_IDENTIFY_CANDIDATES)


def _link_new_report(conn, case_id: int, report, case_is_new: bool) -> None:
    phones, qr_links = _auto_keys(report)
    if phones or qr_links:
        # 자동 연결 키: 신뢰도 높은 판독 번호 + QR(번호·웹 주소). 전화번호 없이 QR만 있어도 연결된다.
        target = link_case_to_phones(conn, case_id, phones, report["business_name"], f"신고 {report['id']}", qr_links)
        # 인쇄된 웹 주소도 이 업체의 것으로 기록해 두면, 나중에 같은 주소가 적힌 현수막의 후보 근거가 된다.
        for k in _printed_link_keys(report):
            conn.execute("INSERT OR IGNORE INTO violator_links(link, violator_id) VALUES (?,?)", (k, target))
        suggest_unlinked_cases(conn, case_id)
        if case_is_new:
            suggest_similar_violators(conn, case_id, report)
        return
    case = conn.execute("SELECT violator_id FROM site_cases WHERE id=?", (case_id,)).fetchone()
    if case["violator_id"] is None:
        # 번호를 못 읽었거나 신뢰도가 낮다 -> 업체 미확인으로 대기열에 반드시 올린다.
        # (업체가 이미 정해진 정비 대상에 붙은 중복 신고라면 그 업체를 그대로 따른다)
        request_identification(conn, case_id, report)


# ============================================================ 진입점
def check_scope(lat: float, lon: float, ad_type: str) -> None:
    """1차 서비스 범위(대전광역시, 현수막) 밖의 신고는 받지 않는다."""
    if ad_type not in config.SUPPORTED_AD_TYPES:
        raise ValueError(f"현재는 현수막만 접수합니다 (받은 종류: {ad_type}).")
    lat_min, lat_max, lon_min, lon_max = config.REGION_BBOX
    if not (lat_min <= lat <= lat_max and lon_min <= lon <= lon_max):
        raise ValueError(f"{config.REGION_NAME} 범위 밖의 위치입니다 ({lat}, {lon}).")


def stored_image_path(path) -> str:
    """DB에 넣을 사진 경로. 프로젝트 폴더 안이면 그 기준 상대경로로 저장한다.
    절대경로로 저장했더니 폴더 이름을 바꾸자(프로젝트 -> project) 모든 사진이 안 열렸다."""
    p = Path(path).resolve()
    try:
        # 양쪽 다 resolve: Windows 짧은 이름(ADMINI~1)과 긴 이름이 섞이면 같은 폴더도 다르게 보인다
        return p.relative_to(config.BASE_DIR.resolve()).as_posix()
    except ValueError:
        return str(p)   # 프로젝트 밖(BG_DATA_DIR 로 옮긴 업로드 폴더 등)은 절대경로 그대로


def image_file(stored: str) -> Path:
    """DB의 사진 경로 -> 실제 파일 경로."""
    p = Path(stored)
    return p if p.is_absolute() else config.BASE_DIR / p


class ReportNotPending(ValueError):
    """이미 분석했거나 없는 신고 (같은 신고가 두 번 분석 대기열에 들어간 경우 등)."""


def register_report(conn: sqlite3.Connection, image_path: str, lat: float, lon: float, reported_at: str,
                    ad_type: str = "banner") -> int:
    """신고를 '분석 대기(pending)'로 저장만 한다. 판독·묶음·연결은 analyze_report 가 한다.

    둘로 나눈 이유: 판독 서버 판독은 장당 수십 초라, 시민 신고는 저장 즉시 접수번호를 돌려주고
    분석은 뒤에서(app/worker.py) 한다. 분석 전 신고는 case_id 가 없어 다른 화면·묶음 계산에 끼지 않는다."""
    check_scope(lat, lon, ad_type)
    reported_at = datetime.fromisoformat(reported_at).isoformat(timespec="seconds")
    with conn:
        return conn.execute(
            """INSERT INTO reports(image_path, lat, lon, reported_at, ad_type, analysis_status, created_at)
               VALUES (?,?,?,?,?,'pending',?)""",
            (stored_image_path(image_path), lat, lon, reported_at, ad_type, _now())).lastrowid


def ingest_report(conn: sqlite3.Connection, image_path: str, lat: float, lon: float, reported_at: str,
                  ad_type: str = "banner", ocr_text: str | None = None,
                  ocr_confidence: float | None = None, ocr_result: OcrResult | None = None) -> dict:
    """신고 1건을 등록하고 그 자리에서 묶음·연결까지 처리한다 (CSV 일괄 등록, 테스트).
    분석 중 오류가 나면 신고는 '분석 대기'로 남고, 앱이 다시 시작할 때 분석 작업자가 이어서 처리한다."""
    report_id = register_report(conn, image_path, lat, lon, reported_at, ad_type)
    return analyze_report(conn, report_id, ocr_text, ocr_confidence, ocr_result)


def analyze_report(conn: sqlite3.Connection, report_id: int, ocr_text: str | None = None,
                   ocr_confidence: float | None = None, ocr_result: OcrResult | None = None) -> dict:
    """분석 대기 신고를 판독하고 중복 묶음·업체 연결까지 처리한 결과를 돌려준다.

    OCR 결과를 직접 주지 않으면(ocr_text=None) OCR 엔진을 돌린다.
    일괄 등록처럼 미리 판독해 둔 경우 ocr_result 로 넘긴다."""
    row = conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
    if row is None or row["analysis_status"] != "pending":
        raise ReportNotPending(f"분석 대기 신고가 아닙니다: {report_id}")
    image_path, lat, lon, reported_at, ad_type = (str(image_file(row["image_path"])), row["lat"], row["lon"],
                                                  row["reported_at"], row["ad_type"])
    # 판독은 오래 걸리므로 DB 트랜잭션 밖에서 한다 (그동안 다른 요청이 DB를 쓸 수 있게)
    biz, guess_name = "", True
    if ocr_text is None:
        res = ocr_result or run_ocr(image_path)
        ocr_text, ocr_confidence, phones = res.text, res.confidence, res.phones
        biz = res.business_name   # 판독 서버(VLM)가 읽은 업체명
        # VLM이 비운 업체명은 빈칸 그대로 둔다: 같은 업체의 다른 신고나 담당자가 채운다.
        # (실사진에서 VLM이 비운 사진에 규칙 추정을 돌리면 업종 줄 '필라테스'를 업체명으로 골랐다)
        guess_name = not res.from_vision
    else:
        found = extract_phones(ocr_text)
        clean = [p.key for p in found if not p.repaired]
        phones = clean or [p.key for p in found]
        if found and not clean:  # 보정으로만 얻은 번호는 입력 신뢰도와 무관하게 자동 연결하지 않는다
            ocr_confidence = min(float(ocr_confidence or 0), 0.5)
    ocr_confidence = float(ocr_confidence or 0)
    if guess_name:
        biz = biz or extract_business_name(ocr_text)   # Windows OCR 등: 글자만 주므로 규칙으로 추정
    feat = image_features(image_path)
    qr_codes = read_qr_codes(image_path)   # 전화번호 없이 QR만 있는 현수막도 업체에 연결하기 위함

    with conn:  # 한 신고의 분석은 하나의 트랜잭션: 중간 오류 시 전부 취소 (신고는 분석 대기로 남음)
        conn.execute(
            """UPDATE reports SET ocr_text=?, ocr_confidence=?, phones=?, business_name=?, urls=?, qr_codes=?,
                                  image_feat=?, analysis_status='done' WHERE id=?""",
            (ocr_text, ocr_confidence, ",".join(phones), biz, ",".join(extract_urls(ocr_text)), "\n".join(qr_codes),
             feat, report_id))
        report = conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()

        case_id, score = find_duplicate_case(conn, report)
        is_new = case_id is None
        if is_new:
            case_id = conn.execute(
                """INSERT INTO site_cases(lat, lon, first_reported_at, last_reported_at, business_name, ad_type)
                   VALUES (?,?,?,?,?,?)""", (lat, lon, reported_at, reported_at, biz, ad_type)).lastrowid
        else:
            conn.execute("""UPDATE site_cases SET
                              first_reported_at = MIN(first_reported_at, ?),
                              last_reported_at  = MAX(last_reported_at, ?),
                              business_name = CASE WHEN business_name='' THEN ? ELSE business_name END
                            WHERE id=?""", (reported_at, reported_at, biz, case_id))
        conn.execute("UPDATE reports SET case_id=?, dup_score=? WHERE id=?",
                     (case_id, round(score, 3) if not is_new else None, report["id"]))
        _link_new_report(conn, case_id, report, is_new)

    case = conn.execute("SELECT violator_id FROM site_cases WHERE id=?", (case_id,)).fetchone()
    return {"report_id": report["id"], "case_id": case_id, "duplicate": not is_new,
            "dup_score": round(score, 3), "phones": phones, "business_name": biz,
            "violator_id": resolve_violator(conn, case["violator_id"])}


def split_report(conn, report_id: int) -> int:
    """신고 1건을 정비 대상에서 떼어 새 정비 대상으로 만든다 (위치로 묶었는데 실제로는 다른 현수막일 때).
    같은 업체의 현수막이므로 업체 연결은 그대로 따라간다. 새 정비 대상 id를 돌려준다."""
    with conn:
        r = conn.execute("SELECT * FROM reports WHERE id=? AND case_id IS NOT NULL", (report_id,)).fetchone()
        if r is None:
            raise ValueError(f"분석이 끝난 신고 #{report_id} 가 없습니다.")
        old = conn.execute("SELECT * FROM site_cases WHERE id=?", (r["case_id"],)).fetchone()
        if conn.execute("SELECT COUNT(*) FROM reports WHERE case_id=?", (old["id"],)).fetchone()[0] < 2:
            raise ValueError("신고가 1건뿐인 정비 대상은 나눌 수 없습니다.")
        new_id = conn.execute(
            """INSERT INTO site_cases(lat, lon, first_reported_at, last_reported_at, business_name, ad_type,
                                     violator_id, status, closed_at) VALUES (?,?,?,?,?,?,?,?,?)""",
            (r["lat"], r["lon"], r["reported_at"], r["reported_at"], r["business_name"] or old["business_name"],
             old["ad_type"], old["violator_id"], old["status"], old["closed_at"])).lastrowid
        conn.execute("UPDATE reports SET case_id=?, dup_score=NULL WHERE id=?", (new_id, report_id))
        conn.execute("""UPDATE site_cases SET
                          first_reported_at=(SELECT MIN(reported_at) FROM reports WHERE case_id=?),
                          last_reported_at=(SELECT MAX(reported_at) FROM reports WHERE case_id=?)
                        WHERE id=?""", (old["id"], old["id"], old["id"]))
        if old["violator_id"] is None:
            request_identification(conn, new_id, r)   # 업체 미확인이면 새 정비 대상도 대기열에 올린다
        _log(conn, "split", f"신고 {report_id}: 정비 대상 {old['id']} -> 새 정비 대상 {new_id}")
    return new_id


def close_case(conn, case_id: int, closed_at: str | None = None) -> None:
    """정비 대상 단위로 한 번만 회수·종결 처리한다. 종결은 담당자가 직접 한다 (철거일이 지나도 자동 종결하지 않음:
    실제로 철거됐는지는 현장을 확인한 담당자만 안다)."""
    with conn:
        # 철거 대기인 것만 바꾼다. 이미 철거 완료된 건을 다시 누르면 철거 일시가 덮어써져 재게시 판단이 틀어진다.
        cur = conn.execute("UPDATE site_cases SET status='closed', closed_at=? WHERE id=? AND status='open'",
                           (closed_at or _now(), case_id))
        if cur.rowcount == 0:
            raise ValueError(f"철거 대기 중인 정비 대상 #{case_id} 가 없습니다.")
        _log(conn, "close_case", f"정비 대상 {case_id} 종결")


# ============================================================ 과태료 부과 처리
def impose_fine(conn, vid: int, removal_day_str: str, memo: str = "") -> int:
    """업체의 한 위반 회차(정기 철거일로 지정)에 과태료 부과 처리를 기록한다.
    부과 권고 회차(config.FINE_FROM_ROUND, '설정' 탭) 이상이고, 아직 처리하지 않은 회차만 받는다.
    시스템은 처분 자체를 하지 않는다. 담당자가 실제 처분한 뒤 '처리했다'는 사실을 남기는 용도다."""
    vid = resolve_violator(conn, vid)
    if conn.execute("SELECT 1 FROM violators WHERE id=?", (vid or -1,)).fetchone() is None:
        raise ValueError(f"위반 주체 #{vid} 가 없습니다.")
    cases = [dict(r) for r in conn.execute("SELECT id, first_reported_at FROM site_cases WHERE violator_id=?", (vid,))]
    rnd = next((r for r in violation_rounds(cases) if r["removal_day"] == removal_day_str), None)
    if rnd is None:
        raise ValueError(f"철거일 {removal_day_str} 에 해당하는 위반 회차가 없습니다.")
    if rnd["no"] < config.FINE_FROM_ROUND:
        raise ValueError(f"{rnd['no']}회차는 계도 단계입니다 (부과 권고 {config.FINE_FROM_ROUND}회차부터, '설정'에서 변경).")
    with conn:
        if conn.execute("SELECT 1 FROM fines WHERE violator_id=? AND removal_day=? AND canceled_at IS NULL",
                        (vid, removal_day_str)).fetchone():
            raise ValueError(f"{rnd['no']}회차는 이미 과태료 부과 처리되었습니다.")
        cur = conn.execute("INSERT INTO fines(violator_id, removal_day, imposed_at, memo) VALUES (?,?,?,?)",
                           (vid, removal_day_str, _now(), (memo or "").strip()))
        _log(conn, "fine", f"주체 {vid} {rnd['no']}회차(철거일 {removal_day_str}) 과태료 부과 처리"
                           + (f": {memo.strip()}" if memo and memo.strip() else ""))
    return cur.lastrowid


def cancel_fine(conn, fine_id: int) -> None:
    """잘못 기록한 부과 처리를 취소한다. 기록은 지우지 않고 취소 시각만 남긴다."""
    with conn:
        cur = conn.execute("UPDATE fines SET canceled_at=? WHERE id=? AND canceled_at IS NULL", (_now(), fine_id))
        if cur.rowcount == 0:
            raise ValueError(f"취소할 과태료 처리 기록 #{fine_id} 가 없습니다.")
        f = conn.execute("SELECT violator_id, removal_day FROM fines WHERE id=?", (fine_id,)).fetchone()
        _log(conn, "fine_cancel", f"주체 {f['violator_id']} 철거일 {f['removal_day']} 과태료 처리 취소 (기록 #{fine_id})")


def approve_candidate(conn, cand_id: int, phone: str | None = None,
                      violator_id: int | None = None, new_business_name: str | None = None) -> None:
    """담당자 승인. 담당자가 직접 정한 값이 제안보다 우선한다.
      phone             : 사진에서 확인한 번호로 연결 (저신뢰 OCR 정정)
      violator_id       : 후보 목록에 없던 기존 업체를 직접 골라 연결
      new_business_name : 번호가 없는 광고물(QR만 등)을 업체명으로 새 업체 등록
    셋 다 없으면 후보가 제안한 업체로 연결한다."""
    with conn:
        cand = conn.execute("SELECT * FROM link_candidates WHERE id=? AND status='pending'", (cand_id,)).fetchone()
        if cand is None:
            raise ValueError("대기 중인 후보가 아닙니다.")
        case = conn.execute("SELECT * FROM site_cases WHERE id=?", (cand["case_id"],)).fetchone()
        chosen = None
        if phone:
            pass  # 번호가 가장 확실한 사실이므로 아래에서 번호로 연결한다
        elif violator_id is not None:
            chosen = resolve_violator(conn, violator_id)
            if conn.execute("SELECT 1 FROM violators WHERE id=?", (chosen or -1,)).fetchone() is None:
                raise ValueError(f"위반 주체 #{violator_id} 가 없습니다.")
        elif new_business_name and new_business_name.strip():
            chosen = _new_violator(conn, new_business_name.strip())
            _log(conn, "new_violator", f"주체 {chosen} 생성 (담당자 등록, 번호 없음: {new_business_name.strip()})")

        if phone:
            key = normalize_phone(phone)
            if key is None:
                raise ValueError(f"전화번호 형식이 아닙니다: {phone}")
            # 담당자가 사진을 보고 확인한 번호가 '사실'이다. 제안된 주체와 다르면 제안은 무시된다.
            link_case_to_phones(conn, case["id"], [key], case["business_name"], f"담당자 확인 후보 {cand_id}")
        elif chosen is not None:
            if case["violator_id"] is None:
                conn.execute("UPDATE site_cases SET violator_id=? WHERE id=?", (chosen, case["id"]))
            else:
                merge_violators(conn, case["violator_id"], chosen, f"담당자 지정 후보 {cand_id}")
        elif cand["violator_id"]:
            target = resolve_violator(conn, cand["violator_id"])
            if case["violator_id"] is None:
                conn.execute("UPDATE site_cases SET violator_id=? WHERE id=?", (target, case["id"]))
                if cand["reason"] == "low_ocr":  # OCR 번호가 맞다고 확인된 것이므로 번호도 확정
                    for p in _split(conn.execute("SELECT group_concat(phones) p FROM reports WHERE case_id=?",
                                                 (case["id"],)).fetchone()["p"]):
                        conn.execute("INSERT OR IGNORE INTO violator_phones VALUES (?,?)", (p, target))
            else:
                merge_violators(conn, case["violator_id"], target, f"담당자 승인 후보 {cand_id}")
        else:
            raise ValueError("업체 미확인 건입니다. 확인한 전화번호를 입력하거나, 기존 업체를 고르거나, 새 업체로 등록하세요.")
        conn.execute("UPDATE link_candidates SET status='approved', decided_at=? WHERE id=?", (_now(), cand_id))
        _resolve_stale_candidates(conn)
        # 이 정비 대상으로 업체가 정해졌으니, 아직 업체 미확인인 다른 정비 대상에 근거가 생겼을 수 있다.
        suggest_unlinked_cases(conn, case["id"])
        _log(conn, "approve", f"후보 {cand_id} 승인 (정비 대상 {case['id']})")


def reject_candidate(conn, cand_id: int) -> int:
    """담당자 반려. '주체 A ≠ 주체 B'라는 같은 주장을 하는 다른 대기 후보도 함께 반려한다.
    반려된 후보 수를 돌려준다."""
    with conn:
        cand = conn.execute("""SELECT l.*, s.violator_id case_violator FROM link_candidates l
                               JOIN site_cases s ON s.id=l.case_id WHERE l.id=? AND l.status='pending'""",
                            (cand_id,)).fetchone()
        if cand is None:
            raise ValueError("대기 중인 후보가 아닙니다.")
        if cand["reason"] == "unidentified":
            # 이 표시를 지울 수 있으면 업체를 모르는 정비 대상이 대기열에서 사라진다 -> 허용하지 않는다.
            raise ValueError("업체 미확인 건은 대기열에서 제외할 수 없습니다. "
                             "확인한 전화번호 입력, 기존 업체 선택, 새 업체 등록 중 하나로 처리하세요.")
        ids = [cand_id]
        own, target = resolve_violator(conn, cand["case_violator"]), resolve_violator(conn, cand["violator_id"])
        if own is not None and target is not None:
            for r in conn.execute("""SELECT l.id, s.violator_id cv, l.violator_id tv FROM link_candidates l
                                     JOIN site_cases s ON s.id=l.case_id WHERE l.status='pending' AND l.id != ?""",
                                  (cand_id,)):
                if {resolve_violator(conn, r["cv"]), resolve_violator(conn, r["tv"])} == {own, target}:
                    ids.append(r["id"])
        conn.executemany("UPDATE link_candidates SET status='rejected', decided_at=? WHERE id=?",
                         [(_now(), i) for i in ids])
        _log(conn, "reject", f"후보 {cand_id} 반려" + (f" (같은 조합 {len(ids) - 1}건 함께 반려)" if len(ids) > 1 else ""))
        return len(ids)
