"""위반 횟수(회차)와 과태료 차수.

위반 1회 = 사진 1장도, 현수막 1장도 아니다. '정기 철거 주기 안에서 적발되었는가'가 기준이다.
  - 단속반이 매주 정해진 요일(config.REMOVAL_WEEKDAY, 기본 월요일)에 철거한다고 본다.
  - 철거일 다음 날부터 다음 철거일까지가 한 주기다. 예) 월요일 철거 -> 화요일~다음 월요일.
    철거일 당일 신고는 철거 전 현수막일 수 있어 끝나는 주기에 넣는다 (하루 유예).
  - 한 주기 안에서 몇 장을 걸었든, 며칠에 걸쳐 발견했든 1회차다.
    (10월 1일에 다 걸었는데 일부를 10월 2일에 발견해도 같은 주기면 같은 회차)
  - 적발된 주기의 수가 위반 회차다. 적발이 없던 주는 세지 않는다.
  - 전제: 정기 철거 때 그 주기 현수막은 모두 철거된다. 철거반이 놓친 현수막이 다음 주에 신고되면
    다음 회차로 잡히므로, 담당자가 회차표에서 확인해야 한다.

과태료 (옥외광고물법 시행령 별표 8, 대전 서구 조례 별표 6):
  - config.FINE_FROM_ROUND 회차부터 '부과 권고'로 표시한다. 그 전은 계도. (운영 방침이라 '설정' 탭에서 바꾼다.
    법령상으로는 1차 위반부터 부과할 수 있다.)
  - 차수는 위반 회차가 아니라 '이미 받은 과태료 처분'으로 정한다. 처분일부터 가중 기간(기본 1년) 안에
    다시 적발되었을 때만 가중하고, 그 기간 안의 처분 중 가장 높은 차수의 다음 차수가 된다.
    처분 전에 이미 적발된 위반은 그 처분 뒤에 부과하더라도 가중하지 않는다 (처분 '후' 재적발이 아니므로).
  - 차수는 config.FINE_MAX_STAGE(기본 3차, '3차 이상')에서 멈춘다.
  - 금액은 현수막 장수·면적별이라 회차 단위로 정할 수 없어 계산하지 않는다.
"""
from datetime import date, datetime, timedelta

from . import config


def _day(ts: str) -> date:
    return datetime.fromisoformat(ts).date()


def removal_day(ts: str) -> date:
    """이 시각에 적발된 현수막이 철거되는 정기 철거일 (당일 포함 이후 첫 철거 요일)."""
    d = _day(ts)
    return d + timedelta(days=(config.REMOVAL_WEEKDAY - d.weekday()) % 7)


def violation_rounds(cases: list[dict]) -> list[dict]:
    """한 업체의 정비 대상들을 철거 주기별 위반 회차로 묶는다.
    cases: [{'id','first_reported_at', ...}]  (정비 대상은 한 주기 안의 현수막 1장이다: pipeline.find_duplicate_case)
    반환: [{'no','first_seen','removal_day','case_ids'}] (오래된 회차부터)"""
    by_cycle: dict[date, dict] = {}
    for c in sorted(cases, key=lambda c: c["first_reported_at"]):
        day = removal_day(c["first_reported_at"])
        r = by_cycle.setdefault(day, {"first_seen": c["first_reported_at"], "removal_day": day.isoformat(),
                                      "case_ids": []})
        r["case_ids"].append(c["id"])
    rounds = [by_cycle[d] for d in sorted(by_cycle)]
    for no, r in enumerate(rounds, 1):
        r["no"] = no
    return rounds


def violation_summary(cases: list[dict]) -> dict:
    """한 업체의 위반 이력 요약 (화면·정렬용).
    count: 위반 회차 수, cases: 적발 개소(정비 대상) 수, last_seen: 마지막 적발 시각, rounds: violation_rounds 결과.
    예전에는 여기서 우선순위 점수(가중합)도 매겼지만, 가중치 근거를 설명할 수 없어 없앴다.
    목록 순서는 queries.list_violators 에서 '과태료 미처리 -> 회차 -> 최근 적발' 로 정한다."""
    rounds = violation_rounds(cases)
    return {"count": len(rounds), "cases": len(cases),
            "last_seen": max((c["last_reported_at"] for c in cases), default=None), "rounds": rounds}


def _aggravates(imposed_at: str, detected_at: str) -> bool:
    """이 처분이 detected_at 의 위반을 가중하는가: 처분 '후' 가중 기간 안에 적발되었으면 그렇다."""
    imposed, detected = datetime.fromisoformat(imposed_at), datetime.fromisoformat(detected_at)
    return imposed <= detected <= imposed + timedelta(days=config.FINE_LOOKBACK_DAYS)


def next_stage(prior: list[dict], detected_at: str) -> int:
    """detected_at 에 적발된 위반에 부과할 차수.
    prior: 이미 받은 처분 [{'imposed_at','stage'}]. 가중하는 처분 중 최고 차수 + 1, 최고 차수에서 멈춘다.
    (처분 '수'가 아니라 최고 차수를 본다: 1년이 지나 1차로 돌아간 뒤 다시 걸리면 2차이지 3차가 아니다.)"""
    top = max((f["stage"] for f in prior if _aggravates(f["imposed_at"], detected_at)), default=0)
    return min(top + 1, config.FINE_MAX_STAGE)


def fine_stage(round_count: int, prior_fines: list[dict] | None = None, detected_at: str | None = None) -> dict:
    """다음 과태료 부과 안내.
    applies: 부과 권고 회차(config.FINE_FROM_ROUND)에 이르렀는가 (아니면 계도 단계).
    stage: detected_at(다음에 처리할 회차의 적발 시각, 없으면 지금)의 위반에 부과할 차수."""
    applies = round_count >= config.FINE_FROM_ROUND
    detected_at = detected_at or datetime.now().isoformat(timespec="seconds")
    return {"applies": applies, "stage": next_stage(prior_fines or [], detected_at) if applies else 0,
            "rounds_to_fine": max(0, config.FINE_FROM_ROUND - round_count)}


def assign_fine_stages(fines: list[dict]) -> None:
    """처리 기록마다 몇 차로 부과된 것인지 매긴다.
    fines: [{'imposed_at','detected_at', ...}] (detected_at = 그 회차의 첫 적발 시각). 처분 순서대로 계산한다."""
    done: list[dict] = []
    for f in sorted(fines, key=lambda f: f["imposed_at"]):
        f["stage"] = next_stage(done, f["detected_at"])
        done.append(f)
