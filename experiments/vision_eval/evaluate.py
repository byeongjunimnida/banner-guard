"""3단계: 판독 결과 채점 -> out/report.md

번호는 모든 엔진의 텍스트를 앱과 같은 규칙(app.phone.extract_phones)으로 뽑아 비교한다.
  - 번호 정답: 정답 번호가 뽑힌 사진 수 (번호가 있는 13장 중)
  - 틀린 번호: 정답이 아닌 번호가 뽑힌 사진 수 (번호 없는 2장에서 뭔가 뽑힌 것 포함)
               틀린 번호는 엉뚱한 업체에 위반을 묶을 수 있어 '못 읽음'보다 위험하다.
  - 업체명: 정답 업체명이 판독 텍스트에 (공백 무시) 들어 있는 사진 수 (15장 중)
  - VLM 은 업체명 칸(business_name)이 정답을 포함하는지도 따로 센다.
"""
import json
import sys

from common import RESULTS, ROOT, labels

sys.path.insert(0, str(ROOT))
from app.phone import extract_phones  # noqa: E402

ENGINE_NAMES = {"windows": "Windows OCR", "paddle": "PaddleOCR (CPU)", "easyocr": "EasyOCR", "qwen": "Qwen2.5-VL-7B 4bit",
                "paddlegpu": "PaddleOCR (GPU)", "qwen25_3b": "Qwen2.5-VL-3B 4bit", "qwen3_4b": "Qwen3-VL-4B 4bit",
                "qwen3_2b": "Qwen3-VL-2B bf16(양자화 없음)"}
VARIANT_NAMES = {"orig": "원본", "crop": "잘라서 편 사진"}


def nospace(s: str) -> str:
    return "".join((s or "").split())


def score(result: dict) -> dict:
    gt = {r["image_file"]: r for r in labels()}
    with_phone = [n for n, r in gt.items() if r["true_phone"]]
    hit, wrong, name, vlm_name, secs, details = 0, 0, 0, 0, [], []
    for n, r in gt.items():
        res = result.get(n)
        if res is None:
            details.append((n, "결과 없음"))
            continue
        keys = {p.key for p in extract_phones(res["text"])}
        true = "".join(c for c in r["true_phone"] if c.isdigit())
        ok = bool(true) and true in keys
        bad = sorted(keys - {true})
        hit += ok
        wrong += bool(bad)
        name += nospace(r["true_advertiser"]) in nospace(res["text"])
        if "parsed" in res:
            vlm_name += nospace(r["true_advertiser"]) in nospace(res["parsed"].get("business_name", ""))
        secs.append(res["seconds"])
        details.append((n, ("O" if ok else "-" if true else "(번호 없음)") + (f" 틀린 번호 {bad}" if bad else "")))
    return {"hit": hit, "n_phone": len(with_phone), "wrong": wrong, "name": name, "n": len(gt),
            "vlm_name": vlm_name if any("parsed" in v for v in result.values()) else None,
            "sec": sum(secs) / len(secs) if secs else 0, "details": details, "count": len(result)}


def main():
    rows, detail_md = [], []
    for p in sorted(RESULTS.glob("*.json")):
        engine, variant = p.stem.split("__")
        s = score(json.loads(p.read_text(encoding="utf-8")))
        vname = f"{s['vlm_name']}/{s['n']}" if s["vlm_name"] is not None else "-"
        meta_file = RESULTS / "meta" / f"{engine}.json"   # GPU 메모리 (측정한 엔진만)
        meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {}
        mem = f"{meta['peak_gb']}GB" if "peak_gb" in meta else "-"
        rows.append(f"| {ENGINE_NAMES.get(engine, engine)} | {VARIANT_NAMES.get(variant, variant)} ({s['count']}장) "
                    f"| **{s['hit']}/{s['n_phone']}** | {s['wrong']} | {s['name']}/{s['n']} | {vname} | {s['sec']:.1f}s "
                    f"| {mem} |")
        detail_md.append(f"\n### {ENGINE_NAMES.get(engine, engine)} · {VARIANT_NAMES.get(variant, variant)}\n")
        detail_md += [f"- {n}: {d}" for n, d in s["details"]]
    report = ("# 글자 판독 엔진 비교 (대전 실사진 15장)\n\n"
              "| 엔진 | 입력 | 번호 정답 | 틀린 번호(장) | 업체명이 텍스트에 | VLM 업체명 칸 | 장당 시간 | GPU 메모리(최대) |\n"
              "|---|---|---|---|---|---|---|---|\n" + "\n".join(rows) + "\n\n## 사진별\n" + "\n".join(detail_md) + "\n")
    out = RESULTS.parent / "report.md"
    out.write_text(report, encoding="utf-8")
    print(report.split("## 사진별")[0])
    print("->", out)


if __name__ == "__main__":
    main()
