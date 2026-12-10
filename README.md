# 배너가드 (Banner Guard)

불법 현수막을 철거해도 같은 업체가 다시 거는 문제를 다루는 행정 지원 시스템입니다.
시민이 사진으로 신고하면 현수막에서 업체 전화번호를 읽어 같은 업체의 과거 기록에 묶고,
몇 번째 위반인지 세어 담당자에게 계도·과태료 부과 권고 단계를 보여 줍니다.

- 2026 하반기 AI·SW 창의융합 경진대회 출품작 (개인)
- AI는 업체 후보와 근거를 정리하는 역할만 하고, 위반 확정과 처분은 담당자가 결정합니다.

> 아래 화면은 가상 업체로 만든 합성 데이터로 찍었습니다.

## 화면

| 담당자 대시보드 | 시민 신고 (모바일) |
|---|---|
| ![대시보드](docs/images/admin_dashboard.png) | <img src="docs/images/citizen_report.png" width="260"> |

| 확인 대기열: 업체를 못 정한 신고를 후보·근거와 함께 보여 줌 | 위반 주체: 업체별 위반 회차와 과태료 단계 |
|---|---|
| ![확인 대기열](docs/images/admin_review.png) | ![위반 주체](docs/images/admin_violator.png) |

| 정비 대상: 철거할 현수막 목록 | 설정: 지자체마다 다른 운영 값 |
|---|---|
| ![정비 대상](docs/images/admin_case.png) | ![설정](docs/images/admin_settings.png) |

## 처리 흐름

```
시민 신고 (사진 + 지도 위치)
  → 판독 서버: 현수막 영역 찾기·정면 보정 (Grounding DINO + SAM)
              → 글자·업체명·번호 읽기 (Qwen2.5-VL-7B, PaddleOCR)
  → 두 엔진이 같은 번호를 읽었거나 QR이 일치  → 기존 업체에 자동 연결
    그 밖의 경우                                → 확인 대기열 (번호·디자인·업체명·위치 근거로 후보 순위)
  → 철거 주기 단위로 위반 회차 계산 → 1·2회차 계도, 3회차부터 과태료 부과 권고
```

## 기술 스택과 선택 이유

| 영역 | 사용 | 이유 |
|---|---|---|
| 백엔드 | FastAPI, SQLite | 설치 없이 바로 실행되는 시연 환경. 표준 SQL만 써서 다른 DB로 옮기기 쉬움 |
| 프론트 | HTML/JS, Leaflet | 빌드 도구 없이 동작. 지도는 OpenStreetMap |
| 현수막 검출 | Grounding DINO + SAM | 학습 데이터 없이 "banner" 문구로 영역을 찾고, 윤곽으로 원근 보정 |
| 판독 | Qwen2.5-VL-7B + PaddleOCR | 비전 언어 모델은 업체명·번호를 구조화해 주고, OCR은 글자를 독립적으로 읽음. 둘이 같은 번호를 읽을 때만 자동 연결해 오연결을 줄임 |
| 이미지 비교 | ORB 특징점 + RANSAC | 같은 인쇄물인지 판단하는 용도라 임베딩보다 설명하기 쉽고 GPU가 필요 없음 |

판독 서버는 별도 프로세스(Python 3.13 + GPU)입니다. 앱의 Python 버전용 torch·paddle 패키지가 없어서 나눴고,
`127.0.0.1`에만 열어 신고 사진이 PC 밖으로 나가지 않게 했습니다. 엔진 비교 실험은 [`experiments/vision_eval`](experiments/vision_eval/README.md)에 있습니다.

## 위반 회차 규칙

- 위반 1회 = 정기 철거 주기 1번 (기본: 매주 월요일 철거). 한 주기에 여러 장을 걸어도 1회로 셉니다.
- 같은 주기에 25m 안에서 찍힌 같은 업체 현수막은 한 건(정비 대상)으로 묶습니다.
- 기준 회차(기본 3회차)부터 과태료 부과 권고로 표시합니다. 과태료 금액은 현수막 장수·면적에 따라 달라서 계산하지 않습니다.
- 철거 요일, 권고 회차, 가중 기간은 설정 화면에서 바꿀 수 있습니다.

## 결과 (대전 실제 촬영 사진 15장 중 번호가 있는 13장, RTX 3070 8GB)

| 항목 | 결과 |
|---|---|
| 번호 자동 연결 | 13장 중 12장 정답, 잘못된 연결 0건 |
| 처리 시간 | 장당 평균 36초 (검출 4.4초 + Qwen 30.8초 + PaddleOCR 0.8초) |
| 판독 서버 없이 Windows OCR만 | 원본 6/13, 보정 후 8/13 |

실제 촬영 사진과 판독 결과에는 실제 업체의 상호·전화번호가 담겨 있어 저장소에 넣지 않았습니다(`data/`는 `.gitignore`).
코드 주석과 테스트에 나오는 업체명·전화번호·주소는 실제 판독에서 나온 표기 형태만 살린 가짜 값입니다.
직접 실행해 볼 때는 합성 데이터(`scripts/generate_synthetic.py`)를 쓰면 됩니다.

## 실행

```powershell
pip install -r requirements.txt
python scripts/create_officer.py <아이디> --name "담당자"     # 담당자 계정 (비밀번호는 프롬프트로 입력)
python scripts/generate_synthetic.py                          # (선택) 합성 데이터 생성
python scripts/import_csv.py data/synthetic/reports.csv
python -m uvicorn app.main:app --port 8000
```

- 시민 화면 `http://localhost:8000/`, 담당자 화면 `http://localhost:8000/admin.html`
- 판독 서버(선택, NVIDIA GPU 필요): 꺼져 있으면 Windows 내장 OCR로 대신 읽습니다.
  ```powershell
  <venv>\Scripts\python -m uvicorn vision_server.server:app --host 127.0.0.1 --port 8100
  ```
- 테스트: `python -m unittest discover -s tests -t .`

## 구조

```
app/            FastAPI 앱 (신고 처리, 업체 연결, 위반 회차, 화면용 조회, 로그인)
static/         시민 신고 화면, 담당자 화면
vision_server/  판독 서버 (현수막 검출·보정, Qwen2.5-VL, PaddleOCR)
experiments/    판독 엔진 비교 실험
scripts/        계정 생성, 합성 데이터, CSV 일괄 등록, 평가
tests/          단위·통합 테스트
```

## 보안·개인정보

- 담당자 API는 로그인 세션(HttpOnly 쿠키)이 있어야 응답하고, 비밀번호는 PBKDF2 해시로만 저장합니다.
- 신고자 이름·연락처는 분석 데이터와 분리해 저장하고, 시민 화면에는 업체 정보를 보여 주지 않습니다.
- 사진은 외부 API로 보내지 않습니다.

## 한계

- GPU 1장으로 한 장씩 처리해 장당 약 36초가 걸립니다. 신고가 몰리면 분석 대기가 쌓입니다.
- 실제 사진 표본이 15장으로 작아, 사진이 늘면 판독·유사도 기준을 다시 맞춰야 합니다.
- QR 인식률이 낮습니다(밤 사진에서 15장 중 3장).
- 같은 업체 현수막 두 장이 25m 안에 붙어 있으면 한 건으로 묶여, 담당자가 직접 나눠야 합니다.
