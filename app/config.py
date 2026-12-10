"""시스템 전역 설정값.

임계값은 scripts/evaluate.py(합성 데이터)와 scripts/evaluate_real.py(실사진 20장)로 측정해 조정했다.
실사진 표본이 작으므로, 실데이터가 늘면 같은 스크립트로 다시 튜닝하는 것을 전제로 한다.
"""
import os
from pathlib import Path

# --- 1차 서비스 범위: 대전광역시의 현수막만 ---
# 전단지·벽보·입간판은 나중에 추가한다. DB의 ad_type 열은 그때를 위해 남겨 둔다.
SUPPORTED_AD_TYPES = {"banner"}
REGION_NAME = "대전광역시"
# 대전 행정구역을 감싸는 사각형(위도 최소, 위도 최대, 경도 최소, 경도 최대).
# 사각형이라 경계 바깥(세종·옥천 일부)도 조금 포함된다. 정확히 하려면 행정경계 폴리곤으로 바꾼다.
REGION_BBOX = (36.18, 36.51, 127.24, 127.56)

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("BG_DATA_DIR", BASE_DIR / "data"))
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = Path(os.environ.get("BG_DB_PATH", DATA_DIR / "banner_guard.db"))
# 로그인 쿠키를 HTTPS 에서만 보내게 할지. 실제 배포(HTTPS)에서는 BG_COOKIE_SECURE=1 로 켠다.
# localhost(HTTP) 개발 중에는 꺼 둬야 로그인이 된다.
COOKIE_SECURE = os.environ.get("BG_COOKIE_SECURE") == "1"

# --- 1단계: 중복 신고 묶음 (신고 -> 정비 대상) ---
DUP_RADIUS_M = 25          # 같은 현수막으로 보는 거리 (스마트폰 GPS 오차 수준). 같은 디자인도 이보다 멀면 다른 현수막
DUP_WINDOW_DAYS = 14       # 이 기간 안의 신고만 같은 현장 후보로 본다
DUP_SIM_THRESHOLD = 0.62   # 이미지·문구 결합 유사도가 이 값 이상이면 같은 현수막

# --- 판독 서버 (vision_server/, Python 3.13 + GPU) ---
# 켜져 있으면 현수막 잘라 펴기 + Qwen2.5-VL + PaddleOCR 로 판독하고, 꺼져 있거나 오류면 Windows OCR 로 대신한다.
# 빈 문자열(BG_VISION_URL=)이면 판독 서버를 쓰지 않는다 (테스트는 이렇게 끈다).
VISION_URL = os.environ.get("BG_VISION_URL", "http://127.0.0.1:8100").rstrip("/")
VISION_TIMEOUT_S = 180     # 사진 1장 판독 대기 상한 (측정: 장당 약 20~40초, 모델이 처음 도는 첫 장은 더 걸림)

# --- OCR 신뢰도 ---
# 이 값 미만으로 읽힌 전화번호는 자동 연결에 쓰지 않고 확인 대기열로 보낸다.
OCR_TRUST_THRESHOLD = 0.80

# --- 2단계: 위반 주체 연결 (정비 대상 -> 위반 주체) ---
# 전화번호가 같으면 자동 연결. 아래 기준은 '같은 주체 추정' 후보로만 쓴다.
LINK_NAME_SIM = 0.80       # 업체명 유사도
# 디자인(이미지) 유사도. 실사진 측정: 같은 디자인 최소 0.72, 다른 디자인 최대 0.47.
# 문구 조건은 뺐다: 실사진은 OCR 문구가 크게 흔들려 같은 디자인도 문구 유사도가 낮게 나온다.
LINK_IMAGE_SIM = 0.65
# 위치 근거: 기존 업체가 게시했던 지점에서 이 거리 안이면 후보로 올린다(기간 제한 없음: 철거 후 재게시).
# 같은 펜스·교차로에 여러 업체가 거는 일이 흔해 위치만으로는 업체를 단정할 수 없다.
# 그래서 위치 점수는 최대 0.5로 두어, 디자인·번호 근거보다 항상 낮게 순위가 매겨지게 한다.
NEARBY_RADIUS_M = 100
NEARBY_MAX_SCORE = 0.5
MAX_IDENTIFY_CANDIDATES = 3   # 업체 미확인 정비 대상 하나에 보여 줄 후보 업체 수

# --- 위반 회차·과태료 (app/violations.py) ---
# 아래 4개는 지자체마다 다를 수 있어 담당자 '설정' 탭에서 바꾼다 (app/settings.py).
# 여기 값은 기본값이고, 저장된 설정이 있으면 앱 시작 시 덮어쓴다.
# 위반 1회 = 정기 철거 주기(철거일 다음 날 ~ 다음 철거일) 안에서 적발.
# 정기 철거 요일 (0=월 ... 6=일). 철거일 당일 신고는 끝나는 주기에 넣는다 (하루 유예).
REMOVAL_WEEKDAY = 0
# 이 회차부터 '부과 권고'. 그 전 회차는 계도 (운영 방침. 법령상은 1차부터 부과 가능).
FINE_FROM_ROUND = 3
# 가중 기간: 과태료 처분일부터 이 일수 안에 다시 적발되면 차수가 오른다 (시행령 별표 8: 최근 1년).
FINE_LOOKBACK_DAYS = 365
# 최고 차수 (시행령 별표 8·대전 서구 조례 별표 6: 3차 이상은 같은 금액).
# 금액은 현수막 장수·면적에 따라 달라 회차 단위로 계산할 수 없으므로 시스템에서 다루지 않는다.
FINE_MAX_STAGE = 3
