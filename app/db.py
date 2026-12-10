"""SQLite 저장소.

제안서는 PostgreSQL + PostGIS 를 예시로 들었다. MVP 단계에서는 설치가 필요 없는
SQLite(파이썬 내장)로 시작하고, 거리 계산은 similarity.haversine_m 로 한다.
테이블 구조는 그대로 PostgreSQL 로 옮길 수 있게 표준 SQL만 사용했다.

데이터 단위 (제안서의 '두 번 묶기'):
  reports(신고 1건) --N:1--> site_cases(정비 대상) --N:1--> violators(위반 주체)
"""
import sqlite3
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS violators (
    id            INTEGER PRIMARY KEY,
    business_name TEXT DEFAULT '',
    -- 1이면 담당자가 확정한 업체명(business_name)을 쓴다. 0이면 신고들의 표기에서 대표 이름을 자동으로 고른다.
    name_confirmed INTEGER NOT NULL DEFAULT 0,
    merged_into   INTEGER REFERENCES violators(id),  -- 다른 주체로 합쳐졌으면 그 id
    created_at    TEXT NOT NULL
);

-- 전화번호 하나는 한 위반 주체에만 속한다. 자동 연결의 기준 테이블.
CREATE TABLE IF NOT EXISTS violator_phones (
    phone       TEXT PRIMARY KEY,
    violator_id INTEGER NOT NULL REFERENCES violators(id)
);

-- 웹 주소 키(QR 코드 주소, 인쇄된 웹 주소) 하나도 한 위반 주체에만 속한다 (phone.link_key 로 정규화).
-- 전화번호 없이 QR만 있는 현수막을 업체에 연결하기 위함.
CREATE TABLE IF NOT EXISTS violator_links (
    link        TEXT PRIMARY KEY,
    violator_id INTEGER NOT NULL REFERENCES violators(id)
);

CREATE TABLE IF NOT EXISTS site_cases (
    id                INTEGER PRIMARY KEY,
    lat               REAL NOT NULL,
    lon               REAL NOT NULL,
    first_reported_at TEXT NOT NULL,
    last_reported_at  TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'open',   -- open / closed(회수·종결)
    closed_at         TEXT,
    violator_id       INTEGER REFERENCES violators(id),
    business_name     TEXT DEFAULT '',
    ad_type           TEXT DEFAULT 'banner'
);

CREATE TABLE IF NOT EXISTS reports (
    id             INTEGER PRIMARY KEY,
    image_path     TEXT NOT NULL,
    lat            REAL NOT NULL,
    lon            REAL NOT NULL,
    reported_at    TEXT NOT NULL,
    ad_type        TEXT DEFAULT 'banner',
    ocr_text       TEXT DEFAULT '',
    ocr_confidence REAL DEFAULT 0,
    phones         TEXT DEFAULT '',   -- 정규화 키, 쉼표 구분
    business_name  TEXT DEFAULT '',
    urls           TEXT DEFAULT '',   -- 판독 글자에서 찾은 웹 주소, 쉼표 구분
    qr_codes       TEXT DEFAULT '',   -- 사진의 QR 코드 내용, 줄바꿈 구분 (app/qr.py)
    image_feat     BLOB,              -- ORB 특징점 (similarity.image_features)
    case_id        INTEGER REFERENCES site_cases(id),
    dup_score      REAL,              -- 기존 정비 대상에 붙을 때의 유사도 (근거 표시용)
    -- pending: 접수만 됨(판독·묶음·연결 전, case_id 없음) / done: 분석 끝 (app/worker.py)
    analysis_status TEXT NOT NULL DEFAULT 'done',
    created_at     TEXT NOT NULL
);

-- 확인 대기열: 담당자 승인 전에는 이력에 합치지 않는다.
CREATE TABLE IF NOT EXISTS link_candidates (
    id          INTEGER PRIMARY KEY,
    case_id     INTEGER NOT NULL REFERENCES site_cases(id),
    violator_id INTEGER REFERENCES violators(id),     -- 제안 대상 (없으면 번호 확인 요청)
    -- unidentified(업체 미확인 표시, 반려 불가) / low_ocr / similar_design / similar_name / nearby_location
    reason      TEXT NOT NULL,
    -- identify: 업체 미확인 정비 대상에 업체를 정해 주는 후보 / merge: 서로 다른 두 주체가 같은지 묻는 후보
    purpose     TEXT NOT NULL DEFAULT 'merge',
    detail      TEXT DEFAULT '',
    score       REAL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'pending',      -- pending / approved / rejected
    created_at  TEXT NOT NULL,
    decided_at  TEXT
);

-- 소상공인시장진흥공단 상가(상권)정보 (scripts/import_stores.py 로 채운다). 업체 정식 상호 확인용 참고 데이터.
-- 전화번호 열은 원본에 없다 -> 자동 연결 키가 아니라 이름을 정하는 근거로만 쓴다 (app/stores.py).
CREATE TABLE IF NOT EXISTS stores (
    store_id  TEXT PRIMARY KEY,     -- 상가업소번호
    name      TEXT NOT NULL,        -- 상호명
    branch    TEXT DEFAULT '',      -- 지점명
    category  TEXT DEFAULT '',      -- 상권업종소분류명
    address   TEXT DEFAULT '',      -- 도로명주소
    lat       REAL NOT NULL,
    lon       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stores_lat ON stores(lat);

-- 자동 병합·승인·반려 기록. 처분 근거를 나중에 추적하기 위함.
CREATE TABLE IF NOT EXISTS audit_log (
    id     INTEGER PRIMARY KEY,
    at     TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT DEFAULT ''
);

-- 과태료 부과 처리 기록. 단위는 '업체의 위반 회차'(정비 대상이 아님)이고, 회차는 그 주기의 정기 철거일로 가리킨다.
-- 회차 번호(1,2,3..)는 업체 병합·분리로 바뀔 수 있지만 철거일은 바뀌지 않기 때문이다.
-- 잘못 누른 기록은 지우지 않고 canceled_at 을 채워 취소한다 (처분 이력 보존).
CREATE TABLE IF NOT EXISTS fines (
    id          INTEGER PRIMARY KEY,
    violator_id INTEGER NOT NULL REFERENCES violators(id),
    removal_day TEXT NOT NULL,          -- 위반 회차의 정기 철거일 (YYYY-MM-DD)
    imposed_at  TEXT NOT NULL,          -- 담당자가 부과 처리한 시각
    memo        TEXT DEFAULT '',        -- 처분 번호 등
    canceled_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_fines_violator ON fines(violator_id);

-- 지자체마다 다른 운영 설정 (담당자 '설정' 탭). 없는 항목은 config.py 의 기본값을 쓴다 (app/settings.py).
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 신고자 정보: 분석(중복 묶음·업체 연결)에는 쓰지 않도록 reports 와 분리해 저장한다 (제안서 개인정보 원칙).
-- receipt_code 는 신고자가 자기 신고의 처리 상태를 조회할 때 쓰는 비밀 접수번호.
CREATE TABLE IF NOT EXISTS report_receipts (
    report_id     INTEGER PRIMARY KEY REFERENCES reports(id),
    receipt_code  TEXT NOT NULL UNIQUE,
    reporter_name TEXT DEFAULT '',
    reporter_contact TEXT DEFAULT '',
    created_at    TEXT NOT NULL
);

-- 담당 공무원 계정과 로그인 세션. 비밀번호·세션 토큰은 해시만 저장한다.
CREATE TABLE IF NOT EXISTS officers (
    id            INTEGER PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    display_name  TEXT DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash  TEXT PRIMARY KEY,
    officer_id  INTEGER NOT NULL REFERENCES officers(id),
    expires_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reports_case ON reports(case_id);
CREATE INDEX IF NOT EXISTS idx_cases_violator ON site_cases(violator_id);
CREATE INDEX IF NOT EXISTS idx_cand_status ON link_candidates(status);
"""


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path or config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn
