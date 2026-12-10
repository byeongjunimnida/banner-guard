"""위반 회차(주 1회 정기 철거 주기 기준)와 과태료 차수.
날짜 참고: 2026-11-30, 12-07, 12-14 는 월요일(정기 철거일)."""
import unittest
from datetime import date
from unittest import mock

from app import config
from app.violations import assign_fine_stages, fine_stage, removal_day, violation_rounds


def case(cid, first):
    return {"id": cid, "first_reported_at": first}


class RoundsTest(unittest.TestCase):
    def test_removal_day_is_next_monday_including_same_day(self):
        self.assertEqual(removal_day("2026-12-01T22:00"), date(2026, 12, 7))    # 화 -> 다음 월
        self.assertEqual(removal_day("2026-12-06T23:00"), date(2026, 12, 7))    # 일 -> 다음 날 월
        self.assertEqual(removal_day("2026-12-07T15:00"), date(2026, 12, 7))    # 월요일 당일 = 철거 전 현수막

    def test_many_banners_same_day_is_one_violation(self):
        cases = [case(i, f"2026-12-01T22:5{i}:00") for i in range(9)]   # 가나: 하룻밤 9곳
        self.assertEqual(len(violation_rounds(cases)), 1)

    def test_found_on_later_days_of_same_week_is_same_round(self):
        # 10/1에 다 걸었는데 일부를 10/2, 그 주 일요일에 발견해도 같은 철거 주기 -> 1회차
        rounds = violation_rounds([case(1, "2026-12-01T10:00"), case(2, "2026-12-02T10:00"),
                                   case(3, "2026-12-06T10:00")])
        self.assertEqual(len(rounds), 1)

    def test_each_week_found_is_next_round(self):
        rounds = violation_rounds([
            case(1, "2026-12-01T22:00"), case(2, "2026-12-01T22:10"),
            case(3, "2026-12-08T21:00"),   # 12/7 철거 후 다시 걸림 -> 2회차
            case(4, "2026-12-22T21:00"),   # 한 주 쉬고 또 -> 3회차 (적발 없는 주는 세지 않음)
        ])
        self.assertEqual([r["case_ids"] for r in rounds], [[1, 2], [3], [4]])
        self.assertEqual([r["removal_day"] for r in rounds], ["2026-12-07", "2026-12-14", "2026-12-28"])

    def test_one_day_grace_after_removal(self):
        # 월요일(철거일) 신고는 끝나는 주기, 화요일 신고부터 새 회차
        rounds = violation_rounds([case(1, "2026-12-03T09:00"), case(2, "2026-12-07T18:00"),
                                   case(3, "2026-12-08T09:00")])
        self.assertEqual([r["case_ids"] for r in rounds], [[1, 2], [3]])

    def test_unordered_input(self):
        rounds = violation_rounds([case(3, "2026-12-08T21:00"), case(1, "2026-12-01T22:00")])
        self.assertEqual([r["case_ids"] for r in rounds], [[1], [3]])

    def test_removal_weekday_from_config(self):
        with mock.patch.object(config, "REMOVAL_WEEKDAY", 2):   # 수요일 철거
            self.assertEqual(removal_day("2026-12-03T10:00"), date(2026, 12, 9))


def _fine(imposed_at: str, stage: int) -> dict:
    return {"imposed_at": imposed_at, "stage": stage}


@mock.patch.object(config, "FINE_FROM_ROUND", 3)
@mock.patch.object(config, "FINE_LOOKBACK_DAYS", 365)
@mock.patch.object(config, "FINE_MAX_STAGE", 3)
class FineTest(unittest.TestCase):
    """차수 계산은 옥외광고물법 시행령 별표 8 기준 (처분 후 1년 안 재적발 시 가중, 3차 이상 동일)."""

    def test_guidance_before_recommended_round(self):
        self.assertFalse(fine_stage(2)["applies"])
        self.assertEqual(fine_stage(2)["rounds_to_fine"], 1)
        # 차수는 회차가 아니라 이전 처분으로 오른다: 처분 없이 5회차여도 첫 부과는 1차
        self.assertEqual([fine_stage(n)["stage"] for n in (3, 4, 5)], [1, 1, 1])

    def test_aggravates_only_when_detected_after_disposition(self):
        prior = [_fine("2026-10-10T09:00:00", 1)]
        self.assertEqual(fine_stage(4, prior, "2026-10-20T09:00:00")["stage"], 2)   # 처분 후 재적발 -> 가중
        self.assertEqual(fine_stage(4, prior, "2026-10-05T09:00:00")["stage"], 1)   # 처분 전에 이미 적발 -> 가중 아님
        self.assertEqual(fine_stage(4, prior, "2027-10-11T09:00:00")["stage"], 1)   # 처분 후 1년 지나 적발

    def test_next_is_highest_in_window_plus_one_capped(self):
        prior = [_fine("2026-01-01T09:00:00", 1), _fine("2026-06-01T09:00:00", 2), _fine("2026-09-01T09:00:00", 3)]
        self.assertEqual(fine_stage(5, prior, "2026-10-01T09:00:00")["stage"], 3)   # 3차 이상은 3차
        # 1·2차 처분은 1년이 지났고 3차 처분만 남아도 다음은 '최고 차수 + 1' -> 3차 (최고 차수에서 멈춤)
        self.assertEqual(fine_stage(5, prior, "2027-08-01T09:00:00")["stage"], 3)
        with mock.patch.object(config, "FINE_MAX_STAGE", 5):
            self.assertEqual(fine_stage(5, prior, "2026-10-01T09:00:00")["stage"], 4)

    def test_assign_stages_in_disposition_order(self):
        fines = [  # 처분 순서: B(1차) -> A(B 처분 전에 적발돼 1차) -> C(A 처분 후 적발돼 2차) -> D(1년 넘어 1차)
            {"imposed_at": "2026-10-20T09:00:00", "detected_at": "2026-10-01T09:00:00"},   # A
            {"imposed_at": "2026-10-15T09:00:00", "detected_at": "2026-10-08T09:00:00"},   # B
            {"imposed_at": "2026-11-20T09:00:00", "detected_at": "2026-11-01T09:00:00"},   # C
            {"imposed_at": "2028-03-01T09:00:00", "detected_at": "2028-02-01T09:00:00"},   # D
        ]
        assign_fine_stages(fines)
        self.assertEqual([f["stage"] for f in fines], [1, 1, 2, 1])


if __name__ == "__main__":
    unittest.main()
