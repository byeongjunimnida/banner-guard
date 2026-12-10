import unittest

from app.phone import (extract_business_name, extract_phones, extract_urls, format_phone, link_key,
                       normalize_phone, representative_name)


class PhoneTest(unittest.TestCase):
    def test_formats_normalize_to_same_key(self):
        for raw in ["010-2345-6789", "010 2345 6789", "010.2345.6789", "01023456789",
                    "O1O-2345-6789", "+82 10-2345-6789", "(010)2345-6789"]:
            self.assertEqual(normalize_phone(raw), "01023456789", raw)

    def test_kinds(self):
        kinds = {p.key: p.kind for p in extract_phones("0505-123-4567 / 02-123-4567 / 1661-2345 / 062-345-6789")}
        self.assertEqual(kinds, {"05051234567": "safe", "021234567": "landline",
                                 "16612345": "rep", "0623456789": "landline"})

    def test_rejects_non_phone(self):
        self.assertEqual(extract_phones("계약금 5% 2026.12.03 Oil 12345"), [])
        self.assertIsNone(normalize_phone("123-4567"))

    def test_multiple_and_dedup(self):
        keys = [p.key for p in extract_phones("문의 010-1111-2222\n상담 010 1111 2222\n0505-999-8888")]
        self.assertEqual(keys, ["01011112222", "05059998888"])
        # 한 줄에 공백 하나로 이어진 두 번호
        keys = [p.key for p in extract_phones("010 1111 2222 0505 999 8888")]
        self.assertEqual(keys, ["01011112222", "05059998888"])

    def test_link_key_normalizes_web_addresses(self):
        for raw in ["https://www.Happy-Land.co.kr/", "http://happy-land.co.kr", "happy-land.co.kr", "www.happy-land.co.kr"]:
            self.assertEqual(link_key(raw), "happy-land.co.kr")
        self.assertEqual(link_key("https://m.site.naver.com/2l873"), "m.site.naver.com/2l873")   # 경로 대소문자 유지
        self.assertNotEqual(link_key("m.site.naver.com/2L873"), link_key("m.site.naver.com/2l873"))
        for not_url in ["tel:010-2345-6789", "010.2345.6789", "한별태권도", ""]:
            self.assertIsNone(link_key(not_url))

    def test_representative_name_picks_core_name_shared_by_variants(self):
        # 실사진(가나) 11건 재분석에서 읽힌 표기 그대로
        names = ["가나피트니스", "가나피트니스", "가나피트니스", "가나피트니스 다라점", "가나",
                 "가나피트니스 & 마바필라테스"]
        self.assertEqual(representative_name(names), "가나피트니스")
        self.assertEqual(representative_name(["", "  "]), "")
        self.assertEqual(representative_name(["한별태권도"]), "한별태권도")
        # 띄어쓰기·기호 차이는 같은 이름으로 센다 (안 그러면 동점이 되어 긴 '행복부동산 둔산점'이 뽑힘)
        picked = representative_name(["행복 부동산", "행복부동산", "행복부동산 둔산점"])
        self.assertEqual(picked.replace(" ", ""), "행복부동산")

    def test_business_name_prefers_line_ending_with_keyword(self):
        text = "선착순 특별분양 계약금 5%\n미래분양홍보관\n0505-123-4567"
        self.assertEqual(extract_business_name(text), "미래분양홍보관")
        self.assertEqual(extract_business_name("행복부동산 010-2345-6789"), "행복부동산")
        self.assertEqual(extract_business_name("아무 문구"), "")

    def test_real_photo_ocr_patterns(self):
        """대전 실사진 OCR에서 실제로 나온 표기들"""
        by_key = lambda t: {p.key: p for p in extract_phones(t)}
        self.assertIn("01055550123", by_key("가니피트니스다라점 010-5555•0123"))   # • 구분자
        self.assertIn("01031415926", by_key("010•3141•5926"))
        p = by_key("- 9010•5555-0123 !")["01055550123"]                         # 전화 아이콘이 9로 읽힘
        self.assertTrue(p.repaired)
        self.assertNotIn("0105555012", by_key("010-555-5012"))                  # 010은 11자리뿐
        self.assertEqual(by_key("010-959510123"), {})                           # 뒤쪽 잡음은 고치지 않음
        p = by_key("가나동 12번지 ☎555-0198")["0425550198"]                      # 지역번호 없는 번호
        self.assertTrue(p.repaired)
        self.assertEqual(by_key("5555-0123"), {})                               # 휴대폰 뒷부분 조각은 무시

    def test_format_phone(self):
        cases = {"01023456789": "010-2345-6789", "05051234567": "0505-123-4567", "021234567": "02-123-4567",
                 "0623456789": "062-345-6789", "16612345": "1661-2345"}
        for key, shown in cases.items():
            self.assertEqual(format_phone(key), shown)

    def test_urls(self):
        self.assertEqual(extract_urls("홈페이지 www.happy-home.co.kr 방문"), ["www.happy-home.co.kr"])


if __name__ == "__main__":
    unittest.main()
