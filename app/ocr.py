"""OCR 엔진 어댑터.

파이프라인은 run_ocr(이미지) -> OcrResult(텍스트, 신뢰도, 번호 목록, 업체명) 하나만 알면 된다.
엔진 선택 순서:
  0) 판독 서버 (vision_server/, config.VISION_URL) - 현수막 잘라 펴기 + Qwen2.5-VL + PaddleOCR.
     두 엔진이 같은 번호를 읽으면 0.9(자동 연결), 한쪽만 읽으면 0.7(확인 대기열) - 아래와 같은 자기 일치도 규칙.
     서버가 꺼져 있거나 오류면 그 사진은 아래 엔진으로 대신 읽는다 (신고 접수가 멈추지 않게).
  1) Windows 내장 OCR (Windows.Media.Ocr, 한국어 언어팩) - 설치 불필요, 무료, 로컬 처리
  2) 없음 -> 번호를 못 읽은 것으로 보고 확인 대기열로 보낸다

Windows OCR은 신뢰도를 주지 않는다. 대신 같은 사진을 여러 배율(1x·2x·3x)로 따로 읽고,
'서로 다른 판독에서 같은 번호가 나온 횟수'로 신뢰도를 매긴다 (자기 일치도, self-consistency).
  - 보정 없이 2회 이상 일치 -> 0.9  (자동 연결 허용)
  - 1회                      -> 0.7  (확인 대기열)
  - 보정으로만 얻음          -> 0.5  (확인 대기열)
"""
import json
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from PIL import Image, ImageOps

from . import config
from .phone import extract_phones

# 판독 전에 사진을 이 크기(긴 변)로 맞춘다. 배율·조각 설정은 이 크기 기준으로 맞춘 값이다.
# 휴대폰 원본(4000x3000)을 그대로 넣으면 3배 확대 시 12000px가 되어 느리고(장당 8.9초)
# 오히려 덜 읽었다 (같은 사진 원본 5/9장 vs 축소본 6/9장).
OCR_BASE_SIDE = 2000
SCALES = (1, 2, 3)                         # 원본 사진 판독 배율
TILE_SCALES = (2,)                         # 조각 판독 배율
TILE_ROWS = ((0, .45), (.27, .73), (.55, 1))
TILE_COLS = ((0, .6), (.4, 1))
_PS_SCRIPT = Path(__file__).with_name("ocr_windows.ps1")


@dataclass
class OcrResult:
    text: str = ""
    confidence: float = 0.0
    phones: list[str] = field(default_factory=list)   # 가장 신뢰도 높은 번호들 (정규화 키)
    business_name: str = ""                            # 판독 서버(VLM)가 읽은 업체명. 다른 엔진은 비워 둔다
    # 판독 서버(VLM) 결과인지. VLM이 업체명을 비웠으면 '확실하지 않음'이라는 뜻이라
    # 규칙 추정으로 메우지 않는다 (규칙은 '필라테스' 같은 업종 줄을 업체명으로 고른 사례가 있음).
    from_vision: bool = False


class VisionServerError(Exception):
    """판독 서버를 쓸 수 없음 (꺼짐·시간 초과·모든 엔진 실패) -> 로컬 엔진으로 대신한다."""


def vision_server_engines() -> list[str]:
    """판독 서버가 응답하면 엔진 목록, 아니면 빈 목록 (일괄 등록·평가 스크립트의 'OCR 엔진' 출력용)."""
    if not config.VISION_URL:
        return []
    try:
        r = httpx.get(f"{config.VISION_URL}/health", timeout=2)
        r.raise_for_status()
        return list(r.json().get("engines", []))
    except (httpx.HTTPError, ValueError):
        return []


def _vision_result(path: str) -> OcrResult:
    try:
        with open(path, "rb") as f:
            r = httpx.post(f"{config.VISION_URL}/read", files={"image": (Path(path).name, f)},
                           timeout=config.VISION_TIMEOUT_S)
        r.raise_for_status()
        body = r.json()
    except (httpx.HTTPError, ValueError, OSError) as e:
        raise VisionServerError(str(e)) from e
    ok = [x for x in body.get("reads", []) if not x.get("error")]
    if not ok:
        raise VisionServerError(f"모든 엔진 실패: {body.get('reads')}")
    # 엔진마다 판독 1번으로 센다 -> 두 엔진이 같은 번호를 읽어야 2번 일치(0.9)
    res = _summarize([x.get("text", "") for x in ok])
    res.business_name = next((x["business_name"] for x in ok if x.get("business_name")), "")
    res.from_vision = True
    return res


def engine_name() -> str:
    if engines := vision_server_engines():
        return "+".join(engines)
    return _local_engine_name()


def _local_engine_name() -> str:
    if sys.platform == "win32" and _PS_SCRIPT.exists():
        return "windows"
    return "none"


def phone_confidence(reads: list[str]) -> dict[str, float]:
    """여러 번의 판독 텍스트에서 번호별 신뢰도를 계산한다."""
    score: dict[str, float] = defaultdict(float)
    for text in reads:
        for p in extract_phones(text):
            score[p.key] += 0.5 if p.repaired else 1.0
    return {k: 0.9 if s >= 2 else 0.7 if s >= 1 else 0.5 for k, s in score.items()}


def _summarize(reads: list[str]) -> OcrResult:
    conf = phone_confidence(reads)
    # 화면 표시·문구 비교용 텍스트: 판독들의 줄을 중복 없이 합친다
    lines = list(dict.fromkeys(ln.strip() for r in reads for ln in r.splitlines() if ln.strip()))
    if not conf:
        return OcrResult("\n".join(lines), 0.0, [])
    best = max(conf.values())
    return OcrResult("\n".join(lines), best, sorted(k for k, c in conf.items() if c == best))


def _call_windows_ocr(paths: list[str], scales) -> list[dict]:
    out = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(_PS_SCRIPT),
         "-Scales", ",".join(map(str, scales)), *paths],
        capture_output=True, timeout=60 + 20 * len(paths) * len(scales))
    if out.returncode != 0:
        raise RuntimeError(out.stderr.decode("utf-8", "replace")[-500:])
    return json.loads(out.stdout.decode("utf-8-sig"))


def _normalize(path: str, tmp: Path) -> str:
    """판독용 사본: EXIF 회전을 적용하고(휴대폰 세로 사진은 회전 정보로만 세로임 -> 안 하면 글자가 누움),
    긴 변을 OCR_BASE_SIDE 이하로 줄인다. 둘 다 필요 없으면 원본을 그대로 쓴다
    (JPEG 재저장만으로도 판독이 미세하게 달라져, 경계선의 판독 1건이 사라진 것을 확인함)."""
    with Image.open(path) as im:
        if im.getexif().get(0x0112, 1) == 1 and max(im.size) <= OCR_BASE_SIDE:
            return path
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((OCR_BASE_SIDE, OCR_BASE_SIDE))
        out = tmp / f"n{len(list(tmp.iterdir()))}.jpg"
        im.save(out, quality=95)
    return str(out)


def _make_tiles(path: str, tmp: Path) -> list[str]:
    """사진을 겹치는 2x3 조각으로 자른다. 거리 사진에서 광고물은 화면 일부라 글자가 작은데,
    조각을 확대해 읽으면 엔진이 글줄을 더 잘 찾는다 (실사진 20장 측정: 번호 판독 7장 -> 9장)."""
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        w, h = im.size
        tiles = []
        for r, (y0, y1) in enumerate(TILE_ROWS):
            for c, (x0, x1) in enumerate(TILE_COLS):
                p = tmp / f"{len(list(tmp.iterdir()))}_{r}{c}.jpg"
                im.crop((int(x0 * w), int(y0 * h), int(x1 * w), int(y1 * h))).save(p, quality=95)
                tiles.append(str(p))
    return tiles


def _windows_reads(paths: list[str]) -> dict[str, list[str]]:
    """원본(1x·2x·3x) + 조각(2x)을 판독해 사진별 판독 텍스트 목록을 돌려준다."""
    reads: dict[str, list[str]] = defaultdict(list)
    with tempfile.TemporaryDirectory() as tmp:
        normalized = {_normalize(p, Path(tmp)): p for p in paths}      # 판독용 사본(또는 원본) -> 원래 경로
        tile_origin = {t: p for n, p in normalized.items() for t in _make_tiles(n, Path(tmp))}
        origin = normalized | tile_origin
        tiles = list(tile_origin)
        for job_paths, scales in [(normalized, SCALES), (tiles, TILE_SCALES)]:
            for item in _call_windows_ocr(job_paths, scales):
                if not item.get("error"):
                    reads[origin[item["path"]]].append("\n".join(ln["text"] for ln in item["lines"]))
    return reads


def run_ocr_batch(paths: list[str]) -> dict[str, OcrResult]:
    """여러 장을 판독한다. 판독 서버가 있으면 먼저 쓰고, 서버로 못 읽은 사진만 로컬 엔진으로 읽는다."""
    results: dict[str, OcrResult] = {}
    if config.VISION_URL:
        for p in paths:
            try:
                results[p] = _vision_result(str(p))
            except VisionServerError:
                pass   # 아래 로컬 엔진으로 대신 읽는다
    rest = [p for p in paths if p not in results]
    return results | (_local_ocr_batch(rest) if rest else {})


def _local_ocr_batch(paths: list[str]) -> dict[str, OcrResult]:
    """이 PC 안의 엔진으로 여러 장을 한 번에 판독한다 (PowerShell 시작 비용을 한 번만 치르기 위함)."""
    if _local_engine_name() == "windows":
        try:
            reads = _windows_reads([str(p) for p in paths])
        except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError):
            reads = {}  # 엔진 실패 시 '못 읽음'으로 처리 -> 확인 대기열
        return {p: _summarize(reads.get(str(p), [])) for p in paths}
    return {p: OcrResult() for p in paths}


def run_ocr(image_path: str) -> OcrResult:
    return run_ocr_batch([image_path])[image_path]
