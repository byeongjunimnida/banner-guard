"""화면(API)에 보여 줄 조회 로직. 쓰기는 pipeline.py, 읽기는 여기로 나눴다."""
from collections import Counter

from . import config
from .phone import representative_name
from .pipeline import resolve_violator
from .violations import assign_fine_stages, fine_stage, violation_summary
from .stores import official_name_candidates


def _name_info(conn, v) -> dict:
    """위반 주체의 표시 이름. 우선순위:
      1) 담당자가 확정한 이름
      2) 상가정보 1순위 후보 (적발 지점 근처 등록 업소 중 읽힌 표기와 이름이 겹치는 곳)
      3) 연결된 신고들의 표기 중 대표 이름 (등록 업소를 못 찾은 경우)
    name_variants: 현수막에 실제로 읽힌 표기와 신고 수, store_candidates: 상가정보 후보 (담당자 판단 근거)."""
    rows = conn.execute("""SELECT r.business_name, r.ocr_text, r.lat, r.lon FROM reports r
                           JOIN site_cases c ON c.id = r.case_id WHERE c.violator_id=?""", (v["id"],)).fetchall()
    names = [r["business_name"] for r in rows if r["business_name"]]
    # 업체명을 못 읽은 신고뿐이면 광고물 전체 글자로 상가정보를 찾는다 (stores.py 보조 방법)
    stores = official_name_candidates(conn, names, [(r["lat"], r["lon"]) for r in rows],
                                      texts=[r["ocr_text"] or "" for r in rows])
    confirmed = bool(v["name_confirmed"])
    if confirmed:
        name, source = v["business_name"], "officer"
    elif stores:
        name, source = stores[0]["name"], "store"
    else:
        name, source = representative_name(names) or v["business_name"], "reports"
    return {"business_name": name, "name_confirmed": confirmed, "name_source": source,
            "store_candidates": stores,
            "name_variants": [{"name": n, "count": c} for n, c in Counter(names).most_common()]}


def stats(conn) -> dict:
    q = lambda sql: conn.execute(sql).fetchone()[0]
    pr = [v["violation"] for v in list_violators(conn)]
    return {
        # 위반 회차(회수 후 재게시) 기준
        "repeat_violators": sum(p["count"] >= 2 for p in pr),
        # 과태료 부과 권고 회차 중 아직 '부과 처리' 기록이 없는 회차 수 (담당자 할 일)
        "fines_pending": sum(p["fines_pending"] for p in pr),
        # 분석이 끝난 신고만 센다. 분석 전 신고는 따로 '사진 분석 대기'로 보여 준다
        "reports": q("SELECT COUNT(*) FROM reports WHERE analysis_status='done'"),
        "analyzing": q("SELECT COUNT(*) FROM reports WHERE analysis_status='pending'"),
        # 담당자의 현장 할 일(철거 대기)과 처리한 양(철거 완료)
        "open_cases": q("SELECT COUNT(*) FROM site_cases WHERE status='open'"),
        "closed_cases": q("SELECT COUNT(*) FROM site_cases WHERE status='closed'"),
        "violators": q("SELECT COUNT(*) FROM violators WHERE merged_into IS NULL"),
        # 대기열 화면의 항목 수와 같게: 업체 미확인 정비 대상 1개(후보 여러 개 포함) = 1건, 업체 병합 후보는 각 1건
        "pending_review": q("""SELECT (SELECT COUNT(DISTINCT case_id) FROM link_candidates WHERE status='pending' AND purpose='identify')
                                    + (SELECT COUNT(*) FROM link_candidates WHERE status='pending' AND purpose!='identify')"""),
        "unlinked_cases": q("SELECT COUNT(*) FROM site_cases WHERE violator_id IS NULL"),
        # 업체 미확인인데 대기열에도 없는 정비 대상. 설계상 항상 0이어야 한다 (0이 아니면 버그).
        "unlinked_not_in_review": q("""SELECT COUNT(*) FROM site_cases c WHERE c.violator_id IS NULL AND NOT EXISTS
                                       (SELECT 1 FROM link_candidates l WHERE l.case_id=c.id
                                          AND l.status='pending' AND l.reason='unidentified')"""),
    }


def list_cases(conn, status: str | None = None) -> list[dict]:
    sql = """SELECT c.*, COUNT(r.id) report_count, MIN(r.id) rep_report_id
             FROM site_cases c JOIN reports r ON r.case_id=c.id"""
    args = []
    if status:
        sql += " WHERE c.status=?"
        args.append(status)
    sql += " GROUP BY c.id ORDER BY c.id DESC"   # 관리 번호 내림차순 = 최근 등록이 위 (번호 순서도 유지)
    out, names = [], {}
    for r in conn.execute(sql, args).fetchall():
        d = dict(r)
        # 업체가 정해진 정비 대상은 위반 주체 화면과 같은 이름을 쓴다 (현수막마다 다르게 읽힌 표기 대신).
        # 정비 대상에 저장된 business_name 은 그 사진에서 읽힌 표기라 '가나', '가나피트니스 다라점'처럼 제각각이다.
        vid = resolve_violator(conn, d["violator_id"])
        if vid is not None:
            if vid not in names:
                names[vid] = _name_info(conn, conn.execute("SELECT * FROM violators WHERE id=?", (vid,)).fetchone())
            d["violator_id"] = vid
            d["business_name"] = names[vid]["business_name"]
            d["name_confirmed"] = names[vid]["name_confirmed"]
            d["name_source"] = names[vid]["name_source"]
        out.append(d)
    return out


def case_reports(conn, case_id: int) -> list[dict]:
    return [dict(r) | {"image_feat": None} for r in
            conn.execute("SELECT * FROM reports WHERE case_id=? ORDER BY reported_at", (case_id,))]


def _violator_cases(conn, vid: int) -> list[dict]:
    rows = conn.execute("""SELECT c.*, COUNT(r.id) report_count, MIN(r.id) rep_report_id
                           FROM site_cases c JOIN reports r ON r.case_id=c.id
                           WHERE c.violator_id=? GROUP BY c.id ORDER BY c.first_reported_at""", (vid,))
    return [dict(r) for r in rows]


def _violation_with_fines(conn, vid: int, cases: list[dict]) -> dict:
    """위반 이력 + 과태료.
    각 회차에 fine_due(부과 권고 여부)와 fine(처리 기록 또는 None)을 붙이고,
    fines_pending = 부과 권고인데 아직 처리하지 않은 회차 수,
    fine = 다음 부과의 차수 (+ pending, last_stage: 화면 표시용)."""
    p = violation_summary(cases)
    p["removal_weekday"] = config.REMOVAL_WEEKDAY   # 회차 설명 문구용 (설정 탭에서 바뀔 수 있어 화면에 고정하지 않음)
    first_seen = {r["removal_day"]: r["first_seen"] for r in p["rounds"]}
    all_fines = [dict(f) for f in conn.execute(
        "SELECT id, removal_day, imposed_at, memo FROM fines WHERE violator_id=? AND canceled_at IS NULL", (vid,))]
    for f in all_fines:   # 가중 여부는 '그 회차의 적발 시각'으로 판단 (회차가 없어진 기록은 철거일로 대신)
        f["detected_at"] = first_seen.get(f["removal_day"], f["removal_day"])
    assign_fine_stages(all_fines)   # 각 기록이 몇 차 처분이었는지
    recs = {f["removal_day"]: f for f in all_fines}
    for r in p["rounds"]:
        r["fine_due"] = r["no"] >= config.FINE_FROM_ROUND
        r["fine"] = recs.pop(r["removal_day"], None)
    pending = [r for r in p["rounds"] if r["fine_due"] and r["fine"] is None]
    p["fines_pending"] = len(pending)
    # 처리 뒤 업체 분리·반려로 그 주기의 적발이 없어진 기록. 숨기지 않고 따로 보여 담당자가 확인하게 한다.
    p["fines_orphan"] = list(recs.values())
    # 다음 부과 차수: 화면의 부과 버튼은 가장 오래된 미처리 회차를 처리하므로 그 회차의 적발 시각 기준
    p["fine"] = fine_stage(p["count"], all_fines, pending[0]["first_seen"] if pending else None) | {
        "pending": p["fines_pending"], "last_stage": max((f["stage"] for f in all_fines), default=0)}
    return p


def _action_order(v: dict) -> tuple:
    """조치 필요 순서: 과태료 미처리가 있는 업체 -> 위반 회차가 많은 업체 -> 최근에 적발된 업체.
    점수 대신 담당자가 그대로 설명할 수 있는 기준만 쓴다."""
    h = v["violation"]
    return (h["fines_pending"] > 0, h["count"], h["last_seen"] or "")


def list_violators(conn) -> list[dict]:
    out = []
    for v in conn.execute("SELECT * FROM violators WHERE merged_into IS NULL"):
        cases = _violator_cases(conn, v["id"])
        phones = [r["phone"] for r in conn.execute("SELECT phone FROM violator_phones WHERE violator_id=?", (v["id"],))]
        out.append({"id": v["id"], "phones": phones, **_name_info(conn, v),
                    "violation": _violation_with_fines(conn, v["id"], cases),
                    "points": [{"lat": c["lat"], "lon": c["lon"], "case_id": c["id"]} for c in cases]})
    out.sort(key=_action_order, reverse=True)
    return out


def violator_detail(conn, vid: int) -> dict | None:
    vid = resolve_violator(conn, vid)
    v = conn.execute("SELECT * FROM violators WHERE id=?", (vid,)).fetchone()
    if v is None:
        return None
    cases = _violator_cases(conn, vid)
    phones = [r["phone"] for r in conn.execute("SELECT phone FROM violator_phones WHERE violator_id=?", (vid,))]
    links = [r["link"] for r in conn.execute("SELECT link FROM violator_links WHERE violator_id=?", (vid,))]
    return {"id": vid, **_name_info(conn, v), "phones": phones, "links": links, "cases": cases,
            "violation": _violation_with_fines(conn, vid, cases)}


def _case_report(conn, case_id: int) -> dict | None:
    rep = conn.execute("""SELECT id, ocr_text, ocr_confidence, lat, lon, reported_at, business_name, phones FROM reports
                          WHERE case_id=? ORDER BY id LIMIT 1""", (case_id,)).fetchone()
    return dict(rep) if rep else None


def _target(conn, vid: int | None) -> dict | None:
    """제안된 업체의 대표 사진·이름·번호 (나란히 비교용)."""
    if not vid:
        return None
    vid = resolve_violator(conn, vid)
    v = conn.execute("SELECT * FROM violators WHERE id=?", (vid,)).fetchone()
    t = conn.execute("""SELECT r.id, r.ocr_text FROM reports r JOIN site_cases s ON s.id=r.case_id
                        WHERE s.violator_id=? ORDER BY r.id LIMIT 1""", (vid,)).fetchone()
    phones = [r["phone"] for r in conn.execute("SELECT phone FROM violator_phones WHERE violator_id=?", (vid,))]
    return {"violator_id": vid, "business_name": _name_info(conn, v)["business_name"] if v else "", "phones": phones,
            "report": dict(t) if t else None}


def review_queue(conn) -> dict:
    """확인 대기열.
      identify: 업체 미확인 정비 대상마다 1장. 후보 업체를 종합 점수순으로 붙인다.
      merge   : 서로 다른 두 업체가 같은 업체인지 묻는 후보."""
    identify: dict[int, dict] = {}
    merge = []
    rows = conn.execute("""SELECT l.* FROM link_candidates l WHERE l.status='pending'
                           ORDER BY l.case_id, l.score DESC, l.id""").fetchall()
    for c in rows:
        d = dict(c)
        if c["purpose"] == "identify":
            g = identify.setdefault(c["case_id"], {"case_id": c["case_id"], "anchor_id": None, "why": "",
                                                   "case_report": _case_report(conn, c["case_id"]),
                                                   "candidates": []})
            if c["reason"] == "unidentified":
                g["anchor_id"], g["why"] = c["id"], c["detail"]
            else:
                g["candidates"].append(d | {"target": _target(conn, c["violator_id"])})
        else:
            merge.append(d | {"case_report": _case_report(conn, c["case_id"]),
                              "target": _target(conn, c["violator_id"])})
    return {"identify": list(identify.values()), "merge": merge}


def receipt_status(conn, code: str) -> dict | None:
    """신고자에게 보여 줄 처리 과정. 업체명·전화번호·다른 신고자 정보 같은 내부 정보는 넣지 않는다."""
    # LEFT JOIN: 분석 전 신고는 아직 정비 대상(site_cases)이 없다
    r = conn.execute("""SELECT k.receipt_code, k.created_at, r.reported_at, r.case_id, r.analysis_status,
                               c.status, c.closed_at, c.violator_id,
                               (SELECT COUNT(*) FROM reports x WHERE x.case_id=r.case_id) AS case_reports
                        FROM report_receipts k JOIN reports r ON r.id=k.report_id
                        LEFT JOIN site_cases c ON c.id=r.case_id WHERE k.receipt_code=?""", (code,)).fetchone()
    if r is None:
        return None
    received = {"step": "접수", "done": True, "detail": f"{r['created_at'].replace('T', ' ')} 접수"}
    if r["analysis_status"] == "pending":
        steps = [received,
                 {"step": "사진 분석", "done": False, "detail": "사진을 분석하고 있습니다. 1~2분 뒤 다시 조회해 주세요."},
                 {"step": "광고 업체 확인", "done": False, "detail": "사진 분석이 끝나면 진행됩니다."},
                 {"step": "현장 처리", "done": False, "detail": "처리 대기 중입니다."}]
        return {"receipt_code": r["receipt_code"], "reported_at": r["reported_at"], "current": "사진 분석",
                "analyzing": True, "steps": steps}
    others = r["case_reports"] - 1
    steps = [
        received,
        {"step": "사진 분석", "done": True,
         "detail": f"같은 현수막 신고 {others}건과 함께 하나의 현장으로 처리됩니다." if others
                   else "새 현장으로 등록되었습니다."},
        {"step": "광고 업체 확인", "done": r["violator_id"] is not None,
         "detail": "광고 업체 확인을 마쳤습니다." if r["violator_id"] else "담당자가 광고 업체를 확인하고 있습니다."},
        {"step": "현장 처리", "done": r["status"] == "closed",
         "detail": f"{r['closed_at'][:10]} 회수·처리 완료" if r["status"] == "closed" else "처리 대기 중입니다."},
    ]
    current = next((s["step"] for s in steps if not s["done"]), "처리 완료")
    return {"receipt_code": r["receipt_code"], "reported_at": r["reported_at"], "current": current,
            "analyzing": False, "steps": steps}


def audit(conn, limit: int = 100) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))]
