"""파이프라인 시나리오 테스트. 합성 현수막 이미지를 임시 폴더에 만들어 사용한다."""
import random
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from fastapi.testclient import TestClient  # noqa: E402
from generate_synthetic import render_banner, take_photo  # noqa: E402

from app import auth, config, db, pipeline, settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.ocr import OcrResult  # noqa: E402

HAPPY = ("행복부동산", "급매 아파트 매매 전세 월세", (200, 30, 40), (255, 255, 255))
MOVE = ("우리이사센터", "포장이사 반포장 최저가", (90, 30, 120), (255, 255, 255))
P1, P2 = (36.35100, 127.38500), (36.37200, 127.31700)   # 대전 둔산·노은, 약 6.5km 떨어진 두 동네


class PipelineTest(unittest.TestCase):
    def setUp(self):
        # 판독 서버를 쓰지 않는다: 서버가 켜져 있는지에 따라 결과가 달라지면 안 되고, GPU 판독은 느리다.
        no_vision = mock.patch.object(config, "VISION_URL", "")
        no_vision.start()
        self.addCleanup(no_vision.stop)
        # 설정 탭 값은 config 에 덮어쓰이므로(app/settings.py) 테스트마다 기본값으로 시작하고 끝나면 되돌린다
        defaults = mock.patch.multiple(config, **settings.DEFAULTS)
        defaults.start()
        self.addCleanup(defaults.stop)
        self.tmp = Path(tempfile.mkdtemp())
        self.conn = db.connect(self.tmp / "t.db")
        self.rng = random.Random(1)
        self.n = 0

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def report(self, adv, phone, pos, when, conf=0.95, text=None, shown_phone=None):
        name, headline, bg, fg = adv
        self.n += 1
        path = self.tmp / f"r{self.n}.jpg"
        take_photo(render_banner(name, headline, phone, bg, fg), self.rng).save(path, quality=85)
        if text is None:
            text = f"{headline}\n{name}\n{shown_phone or phone}"
        return pipeline.ingest_report(self.conn, str(path), pos[0], pos[1], when, ocr_text=text, ocr_confidence=conf)

    def officer_client(self) -> TestClient:
        """담당자 계정을 만들고 로그인한 테스트 클라이언트 (쿠키를 유지한다)."""
        client = TestClient(create_app(self.tmp / "t.db", self.tmp / "up"))
        if not self.conn.execute("SELECT 1 FROM officers WHERE username='officer'").fetchone():
            auth.create_officer(self.conn, "officer", "test-password-1")
        r = client.post("/api/public/login", json={"username": "officer", "password": "test-password-1"})
        self.assertEqual(r.status_code, 200, r.text)
        return client

    def pending(self):
        return self.conn.execute("SELECT * FROM link_candidates WHERE status='pending'").fetchall()

    def qr_report(self, adv, qr_text, pos, when, text=""):
        """전화번호 없이 QR만 있는 현수막 사진 (OpenCV로 실제 QR 을 만들어 사진 오른쪽 아래에 붙인다)."""
        import cv2
        import numpy as np
        from PIL import Image
        name, headline, bg, fg = adv
        self.n += 1
        path = self.tmp / f"q{self.n}.jpg"
        photo = take_photo(render_banner(name, headline, "", bg, fg), self.rng).convert("RGB")
        qr = cv2.QRCodeEncoder.create().encode(qr_text)
        side = photo.height // 3
        qr_img = Image.fromarray(np.pad(qr, 2, constant_values=255)).resize((side, side), Image.NEAREST).convert("RGB")
        photo.paste(qr_img, (photo.width - side - 10, photo.height - side - 10))
        photo.save(path, quality=90)
        return pipeline.ingest_report(self.conn, str(path), pos[0], pos[1], when, ocr_text=text, ocr_confidence=0)

    # ------------------------------------------------------------------ QR·웹 주소
    def test_qr_only_banners_link_to_same_business(self):
        """번호 없이 QR만 있는 현수막(실사진: 한별태권도)도 QR 주소가 같으면 같은 업체로 자동 연결."""
        a = self.qr_report(HAPPY, "https://m.site.naver.com/2l873", P1, "2026-10-01T09:00")
        b = self.qr_report(MOVE, "https://M.SITE.NAVER.COM/2l873/", P2, "2026-10-02T09:00")  # 디자인 달라도 같은 QR
        c = self.qr_report(MOVE, "https://m.site.naver.com/2L873", P2, "2026-10-09T09:00")   # 경로 대소문자 다름 = 다른 주소
        self.assertIsNotNone(a["violator_id"])
        self.assertEqual(a["violator_id"], b["violator_id"])
        self.assertNotEqual(a["violator_id"], c["violator_id"])
        stored = self.conn.execute("SELECT qr_codes FROM reports WHERE id=?", (a["report_id"],)).fetchone()[0]
        self.assertEqual(stored, "https://m.site.naver.com/2l873")
        # QR 의 tel: 은 전화번호로 연결
        d = self.qr_report(HAPPY, "tel:010-2345-6789", P1, "2026-10-03T09:00")
        e = self.report(MOVE, "010-2345-6789", P2, "2026-10-03T09:00")
        self.assertEqual(d["violator_id"], e["violator_id"])

    def test_printed_web_address_is_evidence_not_auto_link(self):
        """판독 글자의 웹 주소는 오타·제작업체 주소 가능성 때문에 자동 연결하지 않고 후보 근거로만."""
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00",
                        text="행복부동산\n010-2345-6789\nwww.happy-land.co.kr")
        b = self.report(MOVE, "", P2, "2026-10-02T09:00", conf=0, text="포장이사\nhttp://happy-land.co.kr/")
        self.assertIsNone(b["violator_id"])
        cand = [c for c in self.pending() if c["case_id"] == b["case_id"] and c["violator_id"] == a["violator_id"]]
        self.assertEqual(len(cand), 1)
        self.assertEqual(cand[0]["reason"], "same_link")

    # ------------------------------------------------------------------
    def test_duplicates_grouped_into_one_site_case(self):
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00")
        b = self.report(HAPPY, "010-2345-6789", (P1[0] + 0.0001, P1[1]), "2026-10-02T15:00", shown_phone="010 2345 6789")
        c = self.report(HAPPY, "010-2345-6789", P1, "2026-10-03T08:00", text="", conf=0)  # OCR 실패여도 이미지로 묶임
        self.assertFalse(a["duplicate"])
        self.assertTrue(b["duplicate"] and c["duplicate"])
        self.assertEqual({a["case_id"], b["case_id"], c["case_id"]}, {a["case_id"]})

    def test_different_banner_on_same_pole_is_separate_case(self):
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00")
        b = self.report(MOVE, "010-4567-8901", P1, "2026-10-01T09:30", text="", conf=0)
        self.assertNotEqual(a["case_id"], b["case_id"])

    def test_same_design_copies_apart_are_separate_cases(self):
        """같은 인쇄물 여러 장(실사진: 육교 양 끝 한별태권도)은 사진이 같아도 GPS 오차 범위 밖이면 다른 현수막."""
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00")
        b = self.report(HAPPY, "010-2345-6789", (P1[0] + 0.0004, P1[1]), "2026-10-01T09:30")  # 약 45m
        self.assertNotEqual(a["case_id"], b["case_id"])
        self.assertEqual(a["violator_id"], b["violator_id"])   # 업체는 같다

    def test_same_business_same_spot_merges_even_if_photo_differs(self):
        """같은 지점 + 같은 업체 키면 사진이 달라도(촬영 방향·디자인 차이) 같은 현수막으로 묶는다.
        반대로 같은 지점이라도 업체 키가 다르면 다른 현수막."""
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00")
        b = self.report(MOVE, "010-2345-6789", (P1[0] + 0.0001, P1[1]), "2026-10-01T10:00")
        c = self.report(HAPPY, "010-9999-8888", P1, "2026-10-01T11:00")
        self.assertEqual(a["case_id"], b["case_id"])
        self.assertNotEqual(a["case_id"], c["case_id"])

    def test_officer_can_split_report_into_new_case(self):
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00")
        b = self.report(HAPPY, "010-2345-6789", P1, "2026-10-02T09:00")
        self.assertEqual(a["case_id"], b["case_id"])
        new = pipeline.split_report(self.conn, b["report_id"])
        self.assertNotEqual(new, a["case_id"])
        old_case, new_case = (self.conn.execute("SELECT * FROM site_cases WHERE id=?", (i,)).fetchone()
                              for i in (a["case_id"], new))
        self.assertEqual(new_case["violator_id"], old_case["violator_id"])   # 업체 연결 유지
        self.assertEqual(old_case["last_reported_at"], "2026-10-01T09:00:00")
        client = self.officer_client()   # 화면의 '분리' 버튼이 부르는 API: 1건뿐이면 400
        r = client.post(f"/api/reports/{b['report_id']}/split")
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("1건뿐", r.json()["detail"])
        # 업체 미확인 정비 대상을 나누면 새 건도 대기열(업체 미확인)에 올라간다
        c = self.report(MOVE, "", P2, "2026-10-01T09:00", conf=0, text="")
        d = self.report(MOVE, "", P2, "2026-10-01T10:00", conf=0, text="")
        self.assertEqual(c["case_id"], d["case_id"])
        new2 = pipeline.split_report(self.conn, d["report_id"])
        self.assertTrue(any(x["case_id"] == new2 and x["reason"] == "unidentified" for x in self.pending()))

    def test_repeat_violation_linked_by_phone(self):
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-09-01T09:00")
        b = self.report(HAPPY, "010-2345-6789", P2, "2026-11-01T09:00", shown_phone="O10.2345.6789")
        self.assertNotEqual(a["case_id"], b["case_id"])          # 다른 현장
        self.assertEqual(a["violator_id"], b["violator_id"])     # 같은 위반 주체

    def test_low_confidence_goes_to_queue_not_auto_link(self):
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-09-01T09:00")
        b = self.report(HAPPY, "010-2345-6789", P2, "2026-11-01T09:00", conf=0.5)
        self.assertIsNone(b["violator_id"])
        cands = self.pending()
        self.assertTrue(any(c["case_id"] == b["case_id"] and c["violator_id"] == a["violator_id"] for c in cands))
        # 담당자가 사진을 보고 번호를 확인해 승인
        anchor = next(c for c in cands if c["reason"] == "unidentified")
        pipeline.approve_candidate(self.conn, anchor["id"], phone="010-2345-6789")
        vid = self.conn.execute("SELECT violator_id FROM site_cases WHERE id=?", (b["case_id"],)).fetchone()[0]
        self.assertEqual(pipeline.resolve_violator(self.conn, vid), a["violator_id"])
        self.assertEqual(self.pending(), [])  # 같은 정비 대상의 다른 후보는 자동 정리

    def test_similar_name_with_different_phone_needs_approval(self):
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-09-01T09:00")
        b = self.report(HAPPY, "0505-111-2222", P2, "2026-11-01T09:00")
        self.assertNotEqual(a["violator_id"], b["violator_id"])  # 자동으로 합치지 않음
        cand = self.pending()[0]
        self.assertIn(cand["reason"], ("similar_name", "similar_design"))
        pipeline.approve_candidate(self.conn, cand["id"])
        self.assertEqual(pipeline.resolve_violator(self.conn, b["violator_id"]), a["violator_id"])
        phones = {r[0] for r in self.conn.execute("SELECT phone FROM violator_phones WHERE violator_id=?",
                                                    (a["violator_id"],))}
        self.assertEqual(phones, {"01023456789", "05051112222"})

    def test_rejection_is_remembered_for_violator_pair(self):
        self.report(HAPPY, "010-2345-6789", P1, "2026-09-01T09:00")
        self.report(HAPPY, "0505-111-2222", P2, "2026-10-01T09:00")
        pipeline.reject_candidate(self.conn, self.pending()[0]["id"])
        self.report(HAPPY, "0505-111-2222", (P2[0] + 0.01, P2[1]), "2026-11-01T09:00")  # 같은 조합의 새 현장
        self.assertEqual(self.pending(), [])

    def test_report_after_closure_is_new_case_same_violator(self):
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00")
        pipeline.close_case(self.conn, a["case_id"], closed_at="2026-10-02T09:00:00")
        b = self.report(HAPPY, "010-2345-6789", P1, "2026-10-05T09:00")   # 회수 후 재게시
        self.assertNotEqual(a["case_id"], b["case_id"])
        self.assertEqual(a["violator_id"], b["violator_id"])

    def test_same_spot_next_week_is_new_case_and_round(self):
        # 2026-10-05 월요일 정기 철거. 같은 주 안의 재신고는 같은 현장, 철거 다음 날 신고는 새로 건 현수막
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00")
        b = self.report(HAPPY, "010-2345-6789", P1, "2026-10-05T15:00")   # 철거일 당일: 같은 현장
        c = self.report(HAPPY, "010-2345-6789", P1, "2026-10-06T09:00")   # 철거 다음 날: 새 현장
        self.assertEqual(a["case_id"], b["case_id"])
        self.assertNotEqual(a["case_id"], c["case_id"])
        from app.queries import violator_detail
        self.assertEqual(violator_detail(self.conn, a["violator_id"])["violation"]["count"], 2)

    def test_violator_name_is_representative_until_officer_confirms(self):
        from app.queries import violator_detail
        name, headline, bg, fg = HAPPY
        vid = None
        for i, (biz, pos) in enumerate([("행복부동산 둔산점", P1), ("행복부동산", P2), ("행복부동산", P2)]):
            path = self.tmp / f"n{i}.jpg"
            take_photo(render_banner(name, headline, "010-2345-6789", bg, fg), self.rng).save(path)
            res = OcrResult(f"{biz}\n010-2345-6789", 0.9, ["01023456789"], biz, from_vision=True)
            vid = pipeline.ingest_report(self.conn, str(path), *pos, f"2026-10-0{i + 1}T09:00", ocr_result=res)["violator_id"]
        v = violator_detail(self.conn, vid)
        # 처음 연결된 신고의 이름('행복부동산 둔산점')이 아니라 여러 표기에 공통인 이름
        self.assertEqual((v["business_name"], v["name_confirmed"]), ("행복부동산", False))
        self.assertEqual(v["name_variants"][0], {"name": "행복부동산", "count": 2})
        # 담당자가 확정하면 그 이름을 쓰고, 해제하면 자동 선택으로 돌아간다
        pipeline.set_violator_name(self.conn, vid, "  행복공인중개사사무소 ")
        self.assertEqual(violator_detail(self.conn, vid)["business_name"], "행복공인중개사사무소")
        pipeline.set_violator_name(self.conn, vid, "")
        self.assertEqual(violator_detail(self.conn, vid)["business_name"], "행복부동산")
        with self.assertRaises(ValueError):
            pipeline.set_violator_name(self.conn, 999, "x")

    def test_site_cases_show_violator_name(self):
        """정비 대상 목록의 업체명은 사진마다 다르게 읽힌 표기가 아니라 위반 주체의 이름(확정 시 확정 이름)."""
        from app.queries import list_cases
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00", text="행복부동산 둔산점\n010-2345-6789")
        self.report(HAPPY, "010-2345-6789", P2, "2026-10-02T09:00", text="행복\n010-2345-6789")
        pipeline.set_violator_name(self.conn, a["violator_id"], "행복공인중개사사무소")
        rows = list_cases(self.conn)
        self.assertEqual({(r["business_name"], r["name_confirmed"]) for r in rows}, {("행복공인중개사사무소", True)})

    def test_store_registry_gives_official_name(self):
        """상가정보에 적발 지점 근처 등록 업소가 있으면, 제각각 읽힌 표기 대신 그 등록 상호를 이름으로 쓴다.
        멀리 있는 같은 체인점, 이름이 겹치지 않는 근처 업소는 후보가 아니다. 담당자 확정이 항상 우선."""
        from app.queries import violator_detail
        stores = [("S1", "행복부동산", "둔산점", "부동산 중개/대리업", "대전 서구 둔산로 1", P1[0] + 0.003, P1[1]),   # 약 330m
                  ("S2", "행복부동산", "노은점", "부동산 중개/대리업", "대전 유성구 노은로 1", P2[0], P2[1] + 0.05),  # 4km+
                  ("S3", "우리이사센터", "", "이사", "대전 서구 둔산로 2", P1[0], P1[1])]                          # 이름 안 겹침
        with self.conn:
            self.conn.executemany("INSERT INTO stores VALUES (?,?,?,?,?,?,?)", stores)
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00", text="행복부동산\n010-2345-6789")
        self.report(HAPPY, "010-2345-6789", (P1[0] + 0.001, P1[1]), "2026-10-02T09:00", text="행복부동산 둔산점\n010-2345-6789")
        v = violator_detail(self.conn, a["violator_id"])
        self.assertEqual((v["business_name"], v["name_source"]), ("행복부동산 둔산점", "store"))
        self.assertEqual([s["name"] for s in v["store_candidates"]], ["행복부동산 둔산점"])
        self.assertEqual(v["store_candidates"][0]["support"], 2)
        pipeline.set_violator_name(self.conn, a["violator_id"], "행복공인중개사사무소")
        self.assertEqual(violator_detail(self.conn, a["violator_id"])["name_source"], "officer")

    def test_store_found_in_full_text_when_name_unread(self):
        """업체명을 못 읽었어도(빈칸) 광고물 전체 글자에 근처 등록 상호가 그대로 있으면 그 상호를 쓴다.
        짧은 상호('주말반')는 홍보 문구에 우연히 들어가므로 맞추지 않는다."""
        from app.queries import violator_detail
        stores = [("S1", "올바른태권도", "", "태권도장", "대전 서구 둔산로 1", P1[0] + 0.003, P1[1]),   # 약 330m
                  ("S2", "주말반", "", "학원", "대전 서구 둔산로 2", P1[0], P1[1])]                       # 짧은 상호
        with self.conn:
            self.conn.executemany("INSERT INTO stores VALUES (?,?,?,?,?,?,?)", stores)
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00",
                        text="주말반 모집 중\n올바른 태권도 둔산\n010-2345-6789")
        self.assertEqual(self.conn.execute("SELECT business_name FROM reports").fetchone()[0], "")  # 이름은 못 읽음
        v = violator_detail(self.conn, a["violator_id"])
        self.assertEqual((v["business_name"], v["name_source"]), ("올바른태권도", "store"))
        self.assertEqual([s["name"] for s in v["store_candidates"]], ["올바른태권도"])

    def test_confirmed_name_survives_merge(self):
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00")
        b = self.report(MOVE, "010-3333-4444", P2, "2026-10-01T09:00")
        pipeline.set_violator_name(self.conn, a["violator_id"], "행복공인중개사사무소")
        with self.conn:
            dst = pipeline.merge_violators(self.conn, a["violator_id"], b["violator_id"], "테스트")
        from app.queries import violator_detail
        v = violator_detail(self.conn, dst)
        self.assertEqual((v["business_name"], v["name_confirmed"]), ("행복공인중개사사무소", True))

    def test_cases_close_only_by_officer(self):
        """철거일이 지나도 자동으로 종결하지 않는다. 담당자가 회수·종결을 눌러야 종결."""
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00")   # 철거일(10-05)이 한참 지난 신고
        client = self.officer_client()
        self.assertEqual(client.get("/api/cases").json()[0]["status"], "open")
        client.post(f"/api/cases/{a['case_id']}/close")
        closed = client.get("/api/cases").json()[0]
        self.assertEqual(closed["status"], "closed")
        # 다시 누르거나 없는 번호면 거절하고, 처음 철거 일시는 그대로 (재게시 판단 기준이라 덮어쓰면 안 됨)
        self.assertEqual(client.post(f"/api/cases/{a['case_id']}/close").status_code, 400)
        self.assertEqual(client.post("/api/cases/999/close").status_code, 400)
        self.assertEqual(client.get("/api/cases").json()[0]["closed_at"], closed["closed_at"])

    # ------------------------------------------------------------------ 업체 파악 누락 방지
    def unlinked_not_in_review(self):
        from app.queries import stats
        return stats(self.conn)["unlinked_not_in_review"]

    def test_unidentified_case_cannot_leave_queue(self):
        b = self.report(MOVE, "010-4567-8901", P2, "2026-10-01T09:00", text="", conf=0)   # 번호 못 읽음
        self.assertIsNone(b["violator_id"])
        anchor = next(c for c in self.pending() if c["reason"] == "unidentified")
        with self.assertRaises(ValueError):
            pipeline.reject_candidate(self.conn, anchor["id"])          # 대기열에서 뺄 수 없다
        with self.assertRaises(ValueError):
            pipeline.approve_candidate(self.conn, anchor["id"])         # 업체를 정하지 않고 승인도 불가
        self.assertEqual(self.unlinked_not_in_review(), 0)
        # 번호가 없는 광고물(QR만 등): 담당자가 업체명으로 새 업체 등록
        pipeline.approve_candidate(self.conn, anchor["id"], new_business_name="우리이사센터")
        vid = self.conn.execute("SELECT violator_id FROM site_cases WHERE id=?", (b["case_id"],)).fetchone()[0]
        self.assertIsNotNone(vid)
        self.assertEqual(self.pending(), [])

    def test_rejecting_all_candidates_keeps_case_in_queue(self):
        self.report(HAPPY, "010-2345-6789", P1, "2026-09-01T09:00")
        b = self.report(HAPPY, "010-2345-6789", P2, "2026-11-01T09:00", text="", conf=0)
        for c in self.pending():
            if c["reason"] != "unidentified":
                pipeline.reject_candidate(self.conn, c["id"])
        left = [c["reason"] for c in self.pending() if c["case_id"] == b["case_id"]]
        self.assertEqual(left, ["unidentified"])
        self.assertEqual(self.unlinked_not_in_review(), 0)

    def test_repost_after_removal_found_by_design_and_location(self):
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-09-01T09:00")
        pipeline.close_case(self.conn, a["case_id"], closed_at="2026-09-03T09:00:00")
        near = (P1[0] + 0.0002, P1[1])   # 약 22m 옆
        b = self.report(HAPPY, "010-2345-6789", near, "2026-10-10T09:00", text="", conf=0)   # 번호 못 읽은 재게시
        c = self.report(MOVE, "010-4567-8901", near, "2026-10-10T10:00", text="", conf=0)    # 같은 자리 다른 업체
        cand = lambda case: [r for r in self.pending() if r["case_id"] == case and r["violator_id"]]
        top = max(cand(b["case_id"]), key=lambda r: r["score"])
        self.assertEqual(top["violator_id"], a["violator_id"])
        self.assertIn("디자인", top["detail"])
        self.assertIn("과거 게시 지점", top["detail"])
        # 다른 업체는 위치 근거만 있어 후보로는 뜨지만 점수가 확실히 낮다 (담당자가 '아님' 처리)
        other = cand(c["case_id"])
        self.assertTrue(all(r["reason"] == "nearby_location" for r in other))
        self.assertTrue(all(r["score"] < top["score"] for r in other))

    def test_later_phone_link_suggests_for_earlier_unidentified(self):
        b = self.report(MOVE, "010-4567-8901", P2, "2026-09-01T09:00", text="", conf=0)   # 먼저 들어온 미확인
        a = self.report(MOVE, "010-4567-8901", P1, "2026-10-01T09:00")                    # 나중에 번호로 확정
        self.assertTrue(any(c["case_id"] == b["case_id"] and c["violator_id"] == a["violator_id"]
                            for c in self.pending()))

    def test_stronger_evidence_updates_existing_candidate(self):
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-09-01T09:00")
        far = (P1[0] + 0.0006, P1[1])                    # 약 67m: 중복 반경 밖, 위치 근거 반경 안
        b = self.report(MOVE, "010-4567-8901", far, "2026-09-01T09:05", text="", conf=0)
        first = next(c for c in self.pending() if c["case_id"] == b["case_id"] and c["violator_id"])
        self.assertEqual(first["reason"], "nearby_location")
        # 같은 업체(행복부동산)로 확정된 정비 대상에 '이사센터' 디자인이 붙으면 근거가 디자인으로 강해진다
        self.conn.execute("UPDATE site_cases SET violator_id=? WHERE id=?", (a["violator_id"], a["case_id"]))
        c = self.report(MOVE, "010-4567-8901", P2, "2026-09-02T09:00", text="", conf=0)
        pipeline.approve_candidate(self.conn, next(x["id"] for x in self.pending()
                                                   if x["case_id"] == c["case_id"] and x["reason"] == "unidentified"),
                                   violator_id=a["violator_id"])
        now = next(x for x in self.pending() if x["id"] == first["id"])
        self.assertEqual(now["reason"], "similar_design")
        self.assertGreater(now["score"], first["score"])

    def test_scope_daejeon_banners_only(self):
        with self.assertRaises(ValueError):
            pipeline.check_scope(37.5665, 126.9780, "banner")     # 서울
        with self.assertRaises(ValueError):
            pipeline.check_scope(P1[0], P1[1], "flyer")
        pipeline.check_scope(P1[0], P1[1], "banner")
        # API 쪽(범위 밖이면 파일도 저장하지 않음)은 test_citizen_report_validation 에서 확인

    def test_api_review_identify_and_pick_existing(self):
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-09-01T09:00")
        b = self.report(MOVE, "010-4567-8901", P2, "2026-10-01T09:00", text="", conf=0)
        client = self.officer_client()
        q = client.get("/api/review").json()
        group = next(g for g in q["identify"] if g["case_id"] == b["case_id"])
        r = client.post(f"/api/review/{group['anchor_id']}/reject")
        self.assertEqual(r.status_code, 400)
        r = client.post(f"/api/review/{group['anchor_id']}/approve", json={"violator_id": a["violator_id"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(client.get("/api/stats").json()["unlinked_cases"], 0)

    def test_api_repeat_round_after_removal(self):
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-09-01T09:00")
        b = self.report(HAPPY, "010-2345-6789", P2, "2026-09-01T10:00")       # 같은 날 다른 곳: 같은 회차
        client = self.officer_client()
        self.assertEqual(client.get("/api/stats").json()["repeat_violators"], 0)
        pipeline.close_case(self.conn, a["case_id"], closed_at="2026-09-02T09:00:00")   # 회수
        pipeline.close_case(self.conn, b["case_id"], closed_at="2026-09-02T09:30:00")
        self.report(HAPPY, "010-2345-6789", P2, "2026-11-01T09:00")           # 회수 후 재게시: 2회차
        self.assertEqual(client.get("/api/stats").json()["repeat_violators"], 1)
        top = client.get("/api/violators").json()[0]
        self.assertEqual((top["violation"]["count"], top["violation"]["cases"]), (2, 3))
        self.assertEqual(top["violation"]["last_seen"], "2026-11-01T09:00:00")
        self.assertFalse(top["violation"]["fine"]["applies"])                  # 3회차부터 부과 권고

    def three_rounds(self, adv=HAPPY, phone="010-2345-6789", pos=P1):
        """주마다 한 번씩 적발 = 3회차 (철거일 10-05, 10-12, 10-19 월요일)."""
        return [self.report(adv, phone, pos, when) for when in
                ("2026-10-01T09:00", "2026-10-08T09:00", "2026-10-15T09:00")]

    def test_api_fine_record_per_round(self):
        """과태료 부과 처리는 업체의 회차(철거일) 단위로 1건. 3회차 미만·중복은 거절, 취소 가능."""
        vid = self.three_rounds()[0]["violator_id"]
        client = self.officer_client()
        self.assertEqual(client.get("/api/stats").json()["fines_pending"], 1)
        rounds = client.get(f"/api/violators/{vid}").json()["violation"]["rounds"]
        self.assertEqual([(r["no"], r["fine_due"], r["fine"]) for r in rounds],
                         [(1, False, None), (2, False, None), (3, True, None)])
        url = f"/api/violators/{vid}/fines"
        self.assertEqual(client.post(url, json={"removal_day": "2026-10-12"}).status_code, 400)   # 2회차: 대상 아님
        self.assertEqual(client.post(url, json={"removal_day": "2026-11-02"}).status_code, 400)   # 없는 회차
        r = client.post(url, json={"removal_day": "2026-10-19", "memo": " 처분 2026-001 "})
        self.assertEqual(r.status_code, 200, r.text)
        fine = r.json()["violation"]["rounds"][2]["fine"]
        self.assertEqual(fine["memo"], "처분 2026-001")
        self.assertEqual(client.post(url, json={"removal_day": "2026-10-19"}).status_code, 400)   # 중복
        self.assertEqual(client.get("/api/stats").json()["fines_pending"], 0)
        # 취소하면 다시 미처리, 두 번 취소는 거절. 기록은 지우지 않고 처리 기록에 남는다
        self.assertEqual(client.post(f"/api/fines/{fine['id']}/cancel").status_code, 200)
        self.assertEqual(client.post(f"/api/fines/{fine['id']}/cancel").status_code, 400)
        self.assertEqual(client.get("/api/stats").json()["fines_pending"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM fines").fetchone()[0], 1)
        actions = [a["action"] for a in client.get("/api/audit").json()]
        self.assertIn("fine", actions)
        self.assertIn("fine_cancel", actions)

    def test_api_fine_stage_by_law(self):
        """차수는 시행령 별표 8 기준: 처분 '후' 1년 안에 다시 적발된 회차만 가중된다."""
        vid = self.three_rounds()[0]["violator_id"]
        self.report(HAPPY, "010-2345-6789", P1, "2026-10-22T09:00")   # 4회차 (철거일 10-26)
        client = self.officer_client()
        fine = client.get(f"/api/violators/{vid}").json()["violation"]["fine"]
        self.assertEqual((fine["applies"], fine["stage"], fine["pending"], fine["last_stage"]), (True, 1, 2, 0))
        url = f"/api/violators/{vid}/fines"
        client.post(url, json={"removal_day": "2026-10-19"})   # 3회차 처분
        # 그 처분이 10-16 에 있었다고 하면, 10-22 에 적발된 4회차는 처분 후 재적발 -> 2차
        with self.conn:
            self.conn.execute("UPDATE fines SET imposed_at='2026-10-16T09:00:00'")
        fine = client.get(f"/api/violators/{vid}").json()["violation"]["fine"]
        self.assertEqual((fine["stage"], fine["pending"], fine["last_stage"]), (2, 1, 1))
        p = client.post(url, json={"removal_day": "2026-10-26"}).json()["violation"]
        self.assertEqual([r["fine"]["stage"] for r in p["rounds"][2:]], [1, 2])
        self.assertEqual((p["fine"]["stage"], p["fine"]["pending"], p["fine"]["last_stage"]), (3, 0, 2))

    def test_api_fine_detected_before_disposition_is_not_aggravated(self):
        """3·4회차를 모두 적발한 뒤 한꺼번에 처분하면, 둘 다 처분 전 위반이라 1차다 (차수는 처분 수가 아니다)."""
        vid = self.three_rounds()[0]["violator_id"]
        self.report(HAPPY, "010-2345-6789", P1, "2026-10-22T09:00")
        client = self.officer_client()
        url = f"/api/violators/{vid}/fines"
        client.post(url, json={"removal_day": "2026-10-26"})
        p = client.post(url, json={"removal_day": "2026-10-19"}).json()["violation"]
        self.assertEqual([r["fine"]["stage"] for r in p["rounds"][2:]], [1, 1])

    def test_api_settings(self):
        """설정 탭: 조회·저장·검증, 저장하면 바로 회차 계산에 반영되고 처리 기록에 남는다."""
        vid = self.three_rounds()[0]["violator_id"]
        client = self.officer_client()
        items = {s["key"]: s for s in client.get("/api/settings").json()}
        self.assertEqual(items["FINE_FROM_ROUND"]["value"], 3)
        self.assertEqual(items["FINE_LOOKBACK_DAYS"]["default"], 365)
        # 잘못된 값은 하나라도 있으면 아무것도 저장하지 않는다
        bad = client.put("/api/settings", json={"FINE_FROM_ROUND": 1, "FINE_MAX_STAGE": 0})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(client.put("/api/settings", json={"NOPE": 1}).status_code, 400)
        self.assertEqual(config.FINE_FROM_ROUND, 3)
        # 계도 없이 1회차부터 부과 권고로 바꾸면 모든 회차가 부과 대상
        r = client.put("/api/settings", json={"FINE_FROM_ROUND": 1})
        self.assertEqual(r.status_code, 200, r.text)
        rounds = client.get(f"/api/violators/{vid}").json()["violation"]["rounds"]
        self.assertEqual([x["fine_due"] for x in rounds], [True, True, True])
        self.assertEqual(client.post(f"/api/violators/{vid}/fines", json={"removal_day": "2026-10-05"}).status_code, 200)
        self.assertIn("settings", [a["action"] for a in client.get("/api/audit").json()])
        # 저장된 설정은 앱을 다시 켜도 유지된다
        config.FINE_FROM_ROUND = 3
        self.officer_client()
        self.assertEqual(config.FINE_FROM_ROUND, 1)

    def test_fine_record_follows_merge(self):
        """업체가 합쳐지면 과태료 처리 기록도 따라간다. 같은 회차에 양쪽 기록이 있으면 하나만 남긴다."""
        from app.queries import violator_detail
        a = self.three_rounds()[0]["violator_id"]
        b = self.three_rounds(MOVE, "010-3333-4444", P2)[0]["violator_id"]
        pipeline.impose_fine(self.conn, a, "2026-10-19")
        pipeline.impose_fine(self.conn, b, "2026-10-19")
        with self.conn:
            dst = pipeline.merge_violators(self.conn, a, b, "테스트")
        rounds = violator_detail(self.conn, dst)["violation"]["rounds"]
        self.assertIsNotNone(rounds[2]["fine"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM fines WHERE canceled_at IS NULL").fetchone()[0], 1)

    def test_violators_in_action_order(self):
        """목록 순서: 과태료 미처리가 있는 업체 -> 위반 회차가 많은 업체 -> 최근 적발 (점수 없음)."""
        from app.queries import list_violators
        happy = self.three_rounds()[0]["violator_id"]                                   # 3회차, 미처리 1
        move = self.report(MOVE, "010-3333-4444", P2, "2026-10-20T09:00")["violator_id"]  # 1회차, 가장 최근
        third = ("새봄학원", "수강생 모집", (20, 90, 40), (255, 255, 255))
        older = [self.report(third, "010-5555-6666", P1, w)["violator_id"]                # 2회차
                 for w in ("2026-09-01T09:00", "2026-09-08T09:00")][0]
        self.assertEqual([v["id"] for v in list_violators(self.conn)], [happy, older, move])
        pipeline.impose_fine(self.conn, happy, "2026-10-19")   # 미처리가 없어지면 회차 순으로 비교
        self.assertEqual([v["id"] for v in list_violators(self.conn)], [happy, older, move])
        self.assertNotIn("score", list_violators(self.conn)[0]["violation"])
        # 화면의 회차 설명 문구는 설정한 철거 요일을 따른다 (고정 문구 '월요일' 아님)
        with mock.patch.object(config, "REMOVAL_WEEKDAY", 2):
            self.assertEqual(list_violators(self.conn)[0]["violation"]["removal_weekday"], 2)

    def test_api_report_image_and_no_officer_upload(self):
        a = self.report(HAPPY, "010-2345-6789", P1, "2026-10-01T09:00")
        client = self.officer_client()
        self.assertEqual(client.get(f"/api/reports/{a['report_id']}/image").status_code, 200)
        # 신고 접수는 시민 신고(/api/public/reports) 하나로만 받는다 (담당자용 업로드 API는 없앰)
        self.assertEqual(client.post("/api/reports").status_code, 405)


class AccessTest(unittest.TestCase):
    """시민은 신고·자기 신고 조회만, 담당자 화면 데이터는 로그인해야만.
    PipelineTest 의 준비·도우미 함수만 빌려 쓴다 (상속하면 그 테스트들이 한 번 더 돈다)."""
    setUp = PipelineTest.setUp
    tearDown = PipelineTest.tearDown
    report = PipelineTest.report
    officer_client = PipelineTest.officer_client

    def public_report(self, client, **over):
        path = self.tmp / f"c{self.n}.jpg"
        self.n += 1
        take_photo(render_banner(HAPPY[0], HAPPY[1], "010-2345-6789", HAPPY[2], HAPPY[3]), self.rng).save(path)
        data = {"lat": P1[0], "lon": P1[1],
                "reporter_name": "홍길동", "reporter_contact": "010-1111-2222"} | over
        with path.open("rb") as f:
            return client.post("/api/public/reports", files={"image": ("p.jpg", f, "image/jpeg")}, data=data)

    def test_officer_data_requires_login(self):
        self.report(HAPPY, "010-2345-6789", P1, "2026-09-01T09:00")
        anon = TestClient(create_app(self.tmp / "t.db", self.tmp / "up"))
        for path in ["/api/stats", "/api/violators", "/api/review", "/api/cases", "/api/reports/1/image", "/api/me"]:
            self.assertEqual(anon.get(path).status_code, 401, path)
        self.assertEqual(anon.post("/api/cases/1/close").status_code, 401)
        self.assertEqual(anon.get("/").status_code, 200)              # 시민 신고 화면은 공개
        officer = self.officer_client()
        self.assertEqual(officer.get("/api/stats").status_code, 200)
        # 로그인해서 본 사진이 로그아웃 뒤 브라우저 캐시에 남지 않도록
        self.assertEqual(officer.get("/api/reports/1/image").headers["cache-control"], "no-store")

    def test_wrong_password_and_logout(self):
        auth.create_officer(self.conn, "kim", "correct-pass")
        client = TestClient(create_app(self.tmp / "t.db", self.tmp / "up"))
        r = client.post("/api/public/login", json={"username": "kim", "password": "wrong-pass"})
        self.assertEqual(r.status_code, 401)
        client.post("/api/public/login", json={"username": "kim", "password": "correct-pass"})
        self.assertEqual(client.get("/api/me").json()["username"], "kim")
        client.post("/api/public/logout")
        self.assertEqual(client.get("/api/me").status_code, 401)
        # 비밀번호·토큰은 원문으로 저장되지 않는다
        self.assertNotIn("correct-pass", self.conn.execute("SELECT password_hash FROM officers").fetchone()[0])

    def test_image_path_survives_project_folder_rename(self):
        """프로젝트 안의 사진은 상대경로로 저장 -> 폴더 이름이 바뀌어도 사진을 찾는다."""
        old_root, new_root = self.tmp / "프로젝트", self.tmp / "project"
        (old_root / "data").mkdir(parents=True)
        name, headline, bg, fg = HAPPY
        take_photo(render_banner(name, headline, "010-2345-6789", bg, fg), self.rng).save(old_root / "data" / "a.jpg")
        with mock.patch.object(config, "BASE_DIR", old_root):
            r = pipeline.ingest_report(self.conn, str(old_root / "data" / "a.jpg"), *P1, "2026-10-01T09:00",
                                       ocr_text="행복부동산 010-2345-6789", ocr_confidence=0.9)
        stored = self.conn.execute("SELECT image_path FROM reports WHERE id=?", (r["report_id"],)).fetchone()[0]
        self.assertEqual(stored, "data/a.jpg")
        old_root.rename(new_root)
        with mock.patch.object(config, "BASE_DIR", new_root):
            self.assertTrue(pipeline.image_file(stored).exists())
        # 프로젝트 밖(업로드 폴더를 따로 둔 경우)은 절대경로 그대로
        outside = self.tmp / "u.jpg"
        self.assertEqual(pipeline.stored_image_path(outside), str(outside.resolve()))

    def test_business_name_from_vision_reader_is_used(self):
        """판독 서버(VLM)가 업체명을 주면 규칙 추정보다 그 이름을 쓴다."""
        path = self.tmp / "v.jpg"
        name, headline, bg, fg = HAPPY
        take_photo(render_banner(name, headline, "010-2345-6789", bg, fg), self.rng).save(path)
        # 규칙 추정이면 첫 줄 '급매 아파트 매매 공인중개사' 같은 줄을 고를 수 있는 텍스트
        res = OcrResult("급매 아파트 매매 공인중개사\n행복부동산\n010-2345-6789", 0.9, ["01023456789"], "행복부동산",
                        from_vision=True)
        r = pipeline.ingest_report(self.conn, str(path), *P1, "2026-10-01T09:00", ocr_result=res)
        self.assertEqual(r["business_name"], "행복부동산")
        self.assertIsNotNone(r["violator_id"])          # 두 엔진 일치(0.9) -> 자동 연결
        name_saved = self.conn.execute("SELECT business_name FROM violators WHERE id=?", (r["violator_id"],)).fetchone()[0]
        self.assertEqual(name_saved, "행복부동산")

    def test_blank_vlm_name_is_not_guessed(self):
        """VLM이 업체명을 비우면 규칙 추정으로 메우지 않는다.
        실사진 225455: VLM은 글자를 다 읽고 업체명만 비웠는데, 규칙은 업종 줄 '필라테스'를 골랐다."""
        text = "4th\n가나창립4주년\n필라테스\n최대혜택\n가나피트니스 다라점\n가나로 12 상가 2층\n010-5555-0123"
        path = self.tmp / "b.jpg"
        name, headline, bg, fg = MOVE
        take_photo(render_banner(name, headline, "010-5555-0123", bg, fg), self.rng).save(path)
        vlm = OcrResult(text, 0.9, ["01055550123"], "", from_vision=True)
        r = pipeline.ingest_report(self.conn, str(path), *P1, "2026-10-01T09:00", ocr_result=vlm)
        self.assertEqual(r["business_name"], "")         # 틀린 이름보다 빈칸
        self.assertIsNotNone(r["violator_id"])           # 번호로는 그대로 자동 연결
        # 비교: 글자만 주는 엔진(Windows OCR 등)은 지금처럼 규칙으로 추정한다
        self.assertEqual(pipeline.extract_business_name(text), "필라테스")
        path2 = self.tmp / "b2.jpg"
        take_photo(render_banner(name, headline, "010-5555-0123", bg, fg), self.rng).save(path2)
        local = OcrResult(text, 0.9, ["01055550123"])
        r2 = pipeline.ingest_report(self.conn, str(path2), *P2, "2026-10-01T09:00", ocr_result=local)
        self.assertEqual(r2["business_name"], "필라테스")

    def test_citizen_report_and_receipt_status(self):
        # 같은 현수막 기존 신고. 시민 신고 일시는 접수 시각이 되므로 같은 철거 주기에 들도록 1분 전으로
        just_before = (datetime.now() - timedelta(minutes=1)).isoformat(timespec="seconds")
        self.report(HAPPY, "010-2345-6789", P1, just_before)
        anon = TestClient(create_app(self.tmp / "t.db", self.tmp / "up"))
        # 판독을 붙잡아 두어 '접수 직후(분석 전)' 상태를 확실히 본다
        release = threading.Event()
        slow_ocr = lambda path: (release.wait(10), OcrResult("급매 아파트 매매 전세 월세\n행복부동산\n010-2345-6789",
                                                              0.9, ["01023456789"]))[1]
        with mock.patch.object(pipeline, "run_ocr", slow_ocr):
            r = self.public_report(anon)
            self.assertEqual(r.status_code, 200, r.text)
            s = r.json()
            self.assertRegex(s["receipt_code"], r"^[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}$")
            self.assertEqual([x["step"] for x in s["steps"]], ["접수", "사진 분석", "광고 업체 확인", "현장 처리"])
            self.assertEqual((s["current"], s["analyzing"]), ("사진 분석", True))   # 분석을 기다리지 않고 응답
            release.set()
            anon.app.state.worker.wait_idle()
        # 업체명·전화번호 같은 내부 정보는 시민에게 내보내지 않는다
        self.assertNotIn("행복부동산", r.text)
        self.assertNotIn("2345", r.text.replace(s["receipt_code"], ""))
        again = anon.get(f"/api/public/receipts/{s['receipt_code'].lower()}")
        self.assertNotIn("행복부동산", again.text)
        again = again.json()
        self.assertEqual(again["receipt_code"], s["receipt_code"])
        self.assertFalse(again["analyzing"])
        self.assertTrue(again["steps"][1]["done"])
        self.assertIn("1건과 함께", again["steps"][1]["detail"])   # 분석 끝 -> 기존 신고와 같은 현장으로 묶임
        self.assertTrue(again["steps"][2]["done"])                  # 번호 일치(0.9) -> 업체 확인됨
        self.assertEqual(anon.get("/api/public/receipts/AAAA-BBBB-CCCC").status_code, 404)
        # 신고자 정보는 분석용 reports 와 분리 저장
        row = self.conn.execute("SELECT reporter_name FROM report_receipts").fetchone()
        self.assertEqual(row[0], "홍길동")
        self.assertNotIn("reporter_name", [c[1] for c in self.conn.execute("PRAGMA table_info(reports)")])

    def test_citizen_report_validation(self):
        anon = TestClient(create_app(self.tmp / "t.db", self.tmp / "up"))
        self.assertEqual(self.public_report(anon, reporter_name="").status_code, 422)    # 필수값 누락 (FastAPI 검증)
        self.assertEqual(self.public_report(anon, reporter_name="   ").status_code, 400)  # 공백뿐인 이름 (직접 검증)
        self.assertEqual(self.public_report(anon, lat=37.5665, lon=126.9780).status_code, 400)  # 서울
        # 시민은 OCR 결과를 직접 넣을 수 없다 (넣어도 무시되고 서버가 판독)
        self.assertEqual(self.public_report(anon, ocr_text="010-9999-9999", ocr_confidence=1).status_code, 200)
        anon.app.state.worker.wait_idle()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM violator_phones WHERE phone='01099999999'").fetchone()[0], 0)
        # 확장자만 jpg 이고 사진이 아닌 파일은 접수하지 않는다 (뒤에서 분석할 수 없으므로)
        r = anon.post("/api/public/reports", files={"image": ("x.jpg", b"not an image", "image/jpeg")},
                      data={"lat": P1[0], "lon": P1[1], "reported_at": "2026-10-01T09:00",
                            "reporter_name": "홍길동", "reporter_contact": "010-1111-2222"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(len(list((self.tmp / "up").iterdir())), 1)   # 거절한 파일은 지움

    def test_citizen_report_time_is_receipt_time_and_place_is_map_pin(self):
        """신고 일시 = 접수 시각(입력·사진 시각 무시). 위치 = 지도 핀, 핀이 없으면 사진 GPS."""
        anon = TestClient(create_app(self.tmp / "t.db", self.tmp / "up"))
        who = {"reporter_name": "홍길동", "reporter_contact": "010-1111-2222"}

        def post(path, data):
            with path.open("rb") as f:
                return anon.post("/api/public/reports", files={"image": ("p.jpg", f, "image/jpeg")}, data=who | data)

        exif = Image.Exif()
        exif[0x8769] = {36867: "2026:10:05 08:30:00"}
        exif[0x8825] = {1: "N", 2: (36.0, 21.0, 3.6), 3: "E", 4: (127.0, 23.0, 6.0)}   # 36.351, 127.385
        p1 = self.tmp / "exif.jpg"
        take_photo(render_banner(*HAPPY[:2], "010-2345-6789", *HAPPY[2:]), self.rng).save(p1, exif=exif)

        # 1) 지도 핀을 보냈으면 그 위치. 일시는 보낸 값·사진 촬영 시각이 아니라 접수 시각
        before = datetime.now().replace(microsecond=0)
        r = post(p1, {"lat": P1[0], "lon": P1[1], "reported_at": "2030-01-01T00:00"})
        self.assertEqual(r.status_code, 200, r.text)
        row = self.conn.execute("SELECT lat, lon, reported_at FROM reports ORDER BY id DESC").fetchone()
        self.assertEqual((row["lat"], row["lon"]), P1)
        self.assertGreaterEqual(datetime.fromisoformat(row["reported_at"]), before)

        # 2) 핀을 보내지 못했으면 사진의 촬영 위치(GPS)
        self.assertEqual(post(p1, {}).status_code, 200)
        row = self.conn.execute("SELECT lat, lon FROM reports ORDER BY id DESC").fetchone()
        self.assertAlmostEqual(row["lat"], 36.351, places=3)
        self.assertAlmostEqual(row["lon"], 127.385, places=3)
        p2 = self.tmp / "plain.jpg"
        take_photo(render_banner(*HAPPY[:2], "010-2345-6789", *HAPPY[2:]), self.rng).save(p2)

        # 3) 위치를 전혀 알 수 없으면 접수하지 않고, 받은 사진도 남기지 않는다
        n_files = len(list((self.tmp / "up").iterdir()))
        r = post(p2, {})
        self.assertEqual(r.status_code, 400)
        self.assertIn("위치", r.json()["detail"])
        self.assertEqual(len(list((self.tmp / "up").iterdir())), n_files)
        anon.app.state.worker.wait_idle()

    def test_pending_reports_resume_on_startup(self):
        """분석 전에 앱이 꺼진 신고는 다음 시작 때 이어서 분석된다."""
        path = self.tmp / "p.jpg"
        name, headline, bg, fg = HAPPY
        take_photo(render_banner(name, headline, "010-2345-6789", bg, fg), self.rng).save(path)
        rid = pipeline.register_report(self.conn, str(path), *P1, "2026-10-01T09:00")
        officer = self.officer_client()          # 앱 시작 -> 남은 분석 대기 신고를 대기열에
        stats = officer.get("/api/stats").json()
        officer.app.state.worker.wait_idle()
        row = self.conn.execute("SELECT analysis_status, case_id FROM reports WHERE id=?", (rid,)).fetchone()
        self.assertEqual(row["analysis_status"], "done")
        self.assertIsNotNone(row["case_id"])
        self.assertIn("analyzing", stats)
        self.assertEqual(officer.get("/api/stats").json()["analyzing"], 0)
        with self.assertRaises(pipeline.ReportNotPending):   # 같은 신고를 두 번 분석하지 않는다
            pipeline.analyze_report(self.conn, rid)

    def test_analysis_error_still_reaches_review_queue(self):
        """판독이 오류로 실패해도 신고가 숨지 않고 '업체 미확인'으로 확인 대기열에 올라간다."""
        anon = TestClient(create_app(self.tmp / "t.db", self.tmp / "up"))
        with mock.patch.object(pipeline, "run_ocr", side_effect=RuntimeError("판독 엔진 오류")):
            self.assertEqual(self.public_report(anon).status_code, 200)
            anon.app.state.worker.wait_idle()
        row = self.conn.execute("SELECT analysis_status, case_id FROM reports").fetchone()
        self.assertEqual(row["analysis_status"], "done")
        reason = self.conn.execute("SELECT reason FROM link_candidates WHERE case_id=? AND status='pending'",
                                   (row["case_id"],)).fetchone()
        self.assertEqual(reason[0], "unidentified")


if __name__ == "__main__":
    unittest.main()
