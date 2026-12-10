"""지자체마다 달라지는 운영 설정. 담당자 화면의 '설정' 탭에서 바꾼다.

정기 철거 요일, 과태료 부과 권고 회차(그 전 회차는 계도), 가중 기간, 최고 차수처럼
조례·운영 방침에 따라 구마다 다른 값을 코드 대신 DB(settings 표)에 둔다.

동작 방식:
  - 기본값은 config.py 에 있다 (모듈을 불러올 때 DEFAULTS 로 기억해 둔다).
  - 저장된 값은 앱 시작 시(load)와 저장 시(update) config 모듈에 덮어써,
    기존 코드(violations.py 등)가 config.X 를 읽는 방식 그대로 새 값을 쓰게 한다.
    앱이 한 프로세스로 도는 MVP라 이 방식으로 충분하다 (여러 서버로 나누면 매번 DB에서 읽도록 바꿔야 함).
"""
from datetime import datetime

from . import config

# 화면에 보일 순서대로. min/max 는 저장 시 검사한다.
DEFINITIONS: dict[str, dict] = {
    "REMOVAL_WEEKDAY": {
        "label": "정기 철거 요일", "type": "weekday", "min": 0, "max": 6,
        "help": "단속반이 매주 현수막을 철거하는 요일. 철거일 다음 날부터 다음 철거일까지를 한 위반 회차로 셉니다. "
                "바꾸면 모든 업체의 회차가 다시 계산되고, 이미 남긴 과태료 처리 기록이 회차와 어긋날 수 있습니다.",
    },
    "FINE_FROM_ROUND": {
        "label": "과태료 부과 권고 회차", "type": "int", "min": 1, "max": 20,
        "help": "이 회차부터 '부과 권고'로 표시하고 부과 처리 버튼을 보여 줍니다. 그 전 회차는 계도 대상으로 표시합니다. "
                "법령상으로는 1차 위반부터 부과할 수 있습니다(옥외광고물법 시행령 별표 8). 계도 없이 바로 부과하려면 1로 둡니다.",
    },
    "FINE_LOOKBACK_DAYS": {
        "label": "가중 기간(일)", "type": "int", "min": 1, "max": 3650,
        "help": "과태료 처분을 받은 날부터 이 기간 안에 다시 적발되면 차수가 오릅니다(이전 처분 중 가장 높은 차수의 다음 차수). "
                "시행령 별표 8 기준 최근 1년 = 365일.",
    },
    "FINE_MAX_STAGE": {
        "label": "최고 차수", "type": "int", "min": 1, "max": 10,
        "help": "차수가 이 값에 이르면 더 오르지 않습니다. 시행령 별표 8·대전 서구 조례 별표 6 기준 3차(3차 이상 같은 금액).",
    },
}

DEFAULTS = {key: getattr(config, key) for key in DEFINITIONS}


def _apply(values: dict[str, int]) -> None:
    for key in DEFINITIONS:
        setattr(config, key, values.get(key, DEFAULTS[key]))


def _stored(conn) -> dict[str, int]:
    return {r["key"]: int(r["value"]) for r in conn.execute("SELECT key, value FROM settings")
            if r["key"] in DEFINITIONS}


def load(conn) -> None:
    """저장된 설정을 config 에 반영한다 (앱 시작 시). 저장 안 된 항목은 기본값."""
    _apply(_stored(conn))


def listing(conn) -> list[dict]:
    stored = _stored(conn)
    return [{"key": key, **d, "value": stored.get(key, DEFAULTS[key]), "default": DEFAULTS[key]}
            for key, d in DEFINITIONS.items()]


def update(conn, values: dict) -> list[dict]:
    """설정을 검사해 저장하고 바로 반영한다. 하나라도 잘못되면 아무것도 저장하지 않는다."""
    clean: dict[str, int] = {}
    for key, raw in values.items():
        d = DEFINITIONS.get(key)
        if d is None:
            raise ValueError(f"알 수 없는 설정입니다: {key}")
        try:
            v = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{d['label']}: 숫자를 입력하세요.") from None
        if not d["min"] <= v <= d["max"]:
            raise ValueError(f"{d['label']}: {d['min']}~{d['max']} 사이로 입력하세요.")
        clean[key] = v
    before = _stored(conn)
    now = datetime.now().isoformat(timespec="seconds")
    with conn:
        for key, v in clean.items():
            conn.execute("""INSERT INTO settings(key, value, updated_at) VALUES (?,?,?)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                         (key, str(v), now))
        changed = [f"{DEFINITIONS[k]['label']} {before.get(k, DEFAULTS[k])} -> {v}"
                   for k, v in clean.items() if before.get(k, DEFAULTS[k]) != v]
        if changed:   # 처분 기준이 바뀐 시점을 나중에 추적할 수 있게 처리 기록에 남긴다
            conn.execute("INSERT INTO audit_log(at, action, detail) VALUES (?,?,?)",
                         (now, "settings", "설정 변경: " + ", ".join(changed)))
    load(conn)
    return listing(conn)
