# 현수막 찾기·글자 판독 비교 실험

앱(Python 3.15)과 분리된 실험. 결과를 보고 앱에 넣을 방식을 정한다. 앱 코드는 바꾸지 않는다.

| 단계 | 파일 | 내용 |
|---|---|---|
| 1 | `crop_deskew.py` | Grounding DINO(현수막 찾기) → SAM(외곽선) → OpenCV 원근 보정 → `out/crops/`, 확인용 `out/debug/` |
| 2 | `run_ocr.py <engine>` | windows / paddle / easyocr / qwen 판독 → `out/results/` |
| 3 | `evaluate.py` | 번호 정답·틀린 번호·업체명·시간 채점 → `out/report.md` |

입력·정답: `data/real_daejeon2/images`, `labels.csv` (15장, 번호 있는 사진 13장)

```powershell
py -3.13 -m venv .venv                          # torch·paddle은 3.15용 설치 파일이 없어 3.13 사용
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python crop_deskew.py
python run_ocr.py windows orig crop             # 기준선: 앱 Python(3.15)으로 실행
.venv\Scripts\python run_ocr.py paddle
.venv\Scripts\python run_ocr.py easyocr
.venv\Scripts\python run_ocr.py qwen
python evaluate.py
```

## 결과 (2026-12-03, RTX 3070, 번호 정답 있는 13장)

| 엔진 | 원본 | 잘라서 편 사진 | 틀린 번호 | 장당 시간(편 사진) |
|---|---|---|---|---|
| Windows OCR (현재 앱) | 6/13 | 8/13 | 0 | 2.3s |
| EasyOCR (GPU) | 7/13 | 8/13 | 1장 | 0.6s |
| PaddleOCR PP-OCRv5 (CPU) | 12/13 | 12/13 | 0 | 37.8s |
| Qwen2.5-VL-7B 4bit (GPU) | 12/13 | 12/13 | 0 | 18.1s |

현수막 찾기·펴기: 15/15 성공, 장당 0.7s. 상세는 `out/report.md`.
(labels.csv 의 '차카피트니스'는 실제 벽보 표기 '차카휘트니스'로 2026-12-07 바로잡음.)

## 2차 결과 (2026-12-07): 작은 VLM, GPU판 PaddleOCR, GPU 시간 나눠 쓰기

모두 잘라서 편 사진, 이미지 토큰 최대 1600개. 업체명(의미)은 영문 로고명(예: CHAKA FITNESS)도 맞음으로 센 값.

| 엔진 | 번호 정답 | 틀린 번호 | 업체명 칸(의미) | 장당 | GPU 메모리(최대) |
|---|---|---|---|---|---|
| Qwen2.5-VL-7B 4bit (현재 서버) | 12/13 | 0 | 13/15 | 22.9s | 7.36GB |
| Qwen3-VL-2B bf16 | 12/13 | 0 | 13/15 (2장 JSON 형식 깨짐) | 14.2s | 5.11GB |
| Qwen3-VL-4B 4bit bf16 | 12/13 | 0 | 4/15 (대부분 빈칸) | 21.4s | 4.53GB |
| Qwen2.5-VL-3B 4bit bf16 | 10/13 | **1** | 7/15 | 22.3s | 3.26GB |
| PaddleOCR GPU | 12/13 | 0 | - | 0.6s | 3.64GB |

판독 서버 순서(자르기 → VLM → Paddle GPU)를 한 프로세스에서 실측 (`share_gpu.py`), 앱 신뢰도 규칙으로 계산:

| 구성 | 자동 연결(맞음) | 자동 연결(틀림) | 장당 전체 | Paddle 직전 빈 GPU |
|---|---|---|---|---|
| 이전 서버: 7B + Paddle CPU | 12/13 | 0 | 약 55~66s | - |
| 7B + Paddle GPU | 12/13 | 0 | 32.1s | 0.59GB (일부 넘침, Paddle 0.6→1.8s) |
| 7B + Paddle GPU (글자 찾기 입력 1280px) → **현재 서버** | 12/13 | 0 | 29.8s | 0.62GB (Paddle 최대 1.68GB) |
| 2B + Paddle GPU | 12/13 | 0 | 15.5s | 2.82GB (여유) |

현재 서버를 실제로 띄워 15장을 `POST /read` 로 보낸 실측: 자동 연결 12/13, 틀림 0, 장당 36.0s
(자르기 4.4 + Qwen 30.8 + Paddle 0.8). 위 29.8s 보다 느린 것은 측정 때 다른 프로그램(브라우저·문서 편집기)이
GPU 메모리를 더 쓰고 있던 탓으로 추정한다 (확인하지 않음).

참고: Qwen2.5-VL-3B 의 틀린 번호는 PaddleOCR 과 일치하지 않아 자동 연결되지 않았다 (교차 확인이 걸러 냄).

이번에 겪은 문제
- `AutoProcessor.from_pretrained(size=...)` 는 Qwen2.5-VL 설정 파일의 max_pixels 에 밀려 무시됨 → 사진이 거의 원본 크기로 들어가
  GPU 11.9GB(넘침), 품질 저하. `min_pixels/max_pixels` 로 줘야 한다. 실제 토큰 수를 결과에 `image_tokens` 로 기록.
- Qwen2.5-VL-3B 를 fp16 으로 계산하면 15장 중 5장이 '!!!!' 로 깨짐 → bf16 으로 해결.
- GPU판 paddle(cuDNN 9.5)과 torch(cuDNN 9.19)를 한 프로세스에 올리면 WinError 127 → paddle 쪽 cuDNN 을 9.19 로 맞춤.

GPU판 paddle 환경 (`.venv_paddlegpu`, 위에서 만든 `.venv` 복사본). 판독 서버는 이 환경만 쓴다.
CPU판 `.venv` 는 2026-12-08 지웠다 (5.6GB, 쓰지 않는 예비). 실험을 다시 하려면 위 순서로 새로 만든다:
```powershell
.venv_paddlegpu\Scripts\python -m pip uninstall -y paddlepaddle
.venv_paddlegpu\Scripts\python -m pip install paddlepaddle-gpu==3.3.1 -i https://www.paddlepaddle.org.cn/packages/stable/cu126/ --extra-index-url https://pypi.org/simple
.venv_paddlegpu\Scripts\python -m pip install nvidia-cudnn-cu12==9.19.0.56 --no-deps   # torch 의 cuDNN 과 맞춤
.venv_paddlegpu\Scripts\python share_gpu.py 7b default
```

Windows에서 겪은 문제: cv2.imwrite 한글 경로 저장 실패(→PIL), paddle을 torch보다 먼저 import 시 DLL 충돌,
paddle oneDNN NotImplementedError(→`enable_mkldnn=False`), transformers 허브 커널의 triton 의존(→`USE_HUB_KERNELS=NO`).

모델은 처음 실행 때 Hugging Face 등에서 내려받는다 (Grounding DINO tiny 0.7GB, SAM base 0.4GB, Qwen2.5-VL-7B 16GB).
`.venv/`, `.venv_paddlegpu/`, `out/` 은 저장소에 올리지 않는다. `out/debug/` 는 `crop_deskew.py` 를 다시 돌리면 생긴다.
