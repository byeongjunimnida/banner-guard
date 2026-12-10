"""합성 시나리오 데이터 생성 (제안서 '데이터 확보 계획' 3번).

같은 현수막을 여러 시민이 다른 각도·밝기로 찍은 신고 사진과, 같은 광고주가
다른 동네·다른 달에 다시 건 현수막을 만들어 낸다. 정답(true_site, true_advertiser)을
CSV에 함께 저장하므로 evaluate.py 로 정확도를 잴 수 있다.

OCR은 실제로 돌리지 않고 '그럴듯한 OCR 결과'를 시뮬레이션한다:
  번호 표기 흔들림(하이픈/공백/점, O↔0), 저신뢰 판독(숫자 1개 오류), 판독 실패.

사용법:  python scripts/generate_synthetic.py [--seed 7] [--out data/synthetic]
"""
import argparse
import csv
import random
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

FONT_DIR = Path("C:/Windows/Fonts")

# (업체명, 문구, 번호 목록, 배경색, 글자색)
# - 미래분양홍보관: 번호 2개 (번호만 비교하면 놓치는 같은 주체 -> 유사도 매칭이 필요)
# - 한빛학원 / 한빛수학학원: 이름이 비슷한 '다른' 업체 (담당자가 반려해야 하는 후보)
ADVERTISERS = [
    ("행복부동산", "급매 아파트 매매 전세 월세", ["010-2345-6789"], (200, 30, 40), (255, 255, 255)),
    ("미래분양홍보관", "선착순 특별분양 계약금 5%", ["0505-123-4567", "010-3456-7890"], (20, 60, 160), (255, 230, 0)),
    ("한빛학원", "겨울방학 특강 수강생 모집", ["042-345-6789"], (250, 220, 40), (20, 20, 20)),
    ("한빛수학학원", "중고등 수학 내신 완성반", ["042-987-6543"], (40, 140, 70), (255, 255, 255)),
    ("바로대출센터", "당일 승인 무서류 상담", ["1661-2345"], (240, 120, 20), (255, 255, 255)),
    ("우리이사센터", "포장이사 반포장 최저가", ["010-4567-8901"], (90, 30, 120), (255, 255, 255)),
    ("스마트인테리어", "욕실 주방 리모델링 견적", ["010-5678-9012"], (30, 30, 30), (240, 200, 60)),
    ("새봄필라테스", "오픈 기념 3개월 할인", ["010-6789-0123"], (230, 140, 170), (60, 20, 40)),
]
# 대전광역시 동네 중심 (둔산, 은행, 유성온천, 관저, 가양, 송촌, 신탄진, 노은)
DONGS = [(36.3510, 127.3850), (36.3285, 127.4270), (36.3540, 127.3415), (36.3000, 127.3370),
         (36.3400, 127.4500), (36.3590, 127.4420), (36.4500, 127.4280), (36.3720, 127.3170)]


# 광고주마다 다른 글꼴을 쓴다. 모든 현수막이 같은 글꼴이면 다른 업체끼리도 글자 모양의 특징점이
# 맞아 떨어져, 실사진(다른 업체 최대 27 인라이어)보다 훨씬 비슷하게(최대 164) 나왔다.
FONT_CHOICES = [("malgunbd.ttf", "malgun.ttf"), ("H2GTRE.TTF", "H2GTRM.TTF"), ("HANDotumB.ttf", "HANDotum.ttf"),
                ("H2HDRM.TTF", "H2PORM.TTF"), ("HANBatangB.ttf", "HANBatang.ttf"), ("H2MJSM.TTF", "H2MJRE.TTF"),
                ("HanSantteutDotum-Bold.ttf", "HanSantteutDotum-Regular.ttf"), ("H2GSRB.TTF", "H2GPRM.TTF")]


def font(size: int, bold: bool = False, family: int = 0):
    name = FONT_CHOICES[family % len(FONT_CHOICES)][0 if bold else 1]
    for cand in (name, "malgunbd.ttf" if bold else "malgun.ttf"):
        try:
            return ImageFont.truetype(str(FONT_DIR / cand), size)
        except OSError:
            continue
    return ImageFont.load_default()


def render_banner(name, headline, phone, bg, fg) -> Image.Image:
    """광고주마다 고유한 디자인(배치·글자 크기·장식)을 만든다.
    디자인은 업체명으로 시드를 고정해, 같은 광고주는 번호가 달라도 같은 디자인을 쓴다."""
    lr = random.Random(name)
    family = lr.randrange(len(FONT_CHOICES))
    w, h = lr.choice([(900, 300), (1000, 280), (840, 320)])
    im = Image.new("RGB", (w, h), bg)
    d = ImageDraw.Draw(im)
    accent = tuple(255 - c for c in bg)
    for _ in range(lr.randint(2, 5)):                    # 장식 도형
        x, y, r = lr.randint(0, w), lr.randint(0, h), lr.randint(20, 90)
        shape = d.ellipse if lr.random() < 0.5 else d.rectangle
        shape((x - r, y - r, x + r, y + r), fill=accent)
    if lr.random() < 0.6:
        d.rectangle((8, 8, w - 9, h - 9), outline=fg, width=lr.randint(3, 10))
    hs, ns, ps = lr.randint(48, 64), lr.randint(36, 50), lr.randint(54, 70)
    hx, px = lr.randint(25, 120), lr.choice([30, w // 3, w // 2 - 60])
    lines = [(headline, hs, True, hx), (name, ns, False, lr.randint(25, 300)), (phone, ps, True, px)]
    lr.shuffle(lines)                                    # 줄 순서도 광고주마다 다르게
    y = lr.randint(15, 35)
    for text, size, bold, x in lines:
        d.text((x, y), text, font=font(size, bold, family), fill=fg)
        y += size + lr.randint(15, 30)
    return im


def take_photo(banner: Image.Image, rng: random.Random) -> Image.Image:
    """현수막을 거리 사진처럼 보이게: 배경 위에 크기·위치·각도·밝기를 바꿔 합성."""
    W, H = 1024, 768
    sky = tuple(rng.randint(150, 210) for _ in range(3))
    photo = Image.new("RGB", (W, H), sky)
    d = ImageDraw.Draw(photo)
    d.rectangle((0, int(H * 0.7), W, H), fill=tuple(rng.randint(70, 110) for _ in range(3)))  # 도로
    scale = rng.uniform(0.70, 0.90)
    b = banner.resize((int(W * scale), int(W * scale / 3)))
    b = b.rotate(rng.uniform(-6, 6), expand=True, fillcolor=sky)
    x = rng.randint(0, max(0, W - b.width))
    y = rng.randint(int(H * 0.15), max(int(H * 0.15), int(H * 0.6) - b.height // 2))
    photo.paste(b, (x, y))
    photo = ImageEnhance.Brightness(photo).enhance(rng.uniform(0.75, 1.2))
    if rng.random() < 0.4:
        photo = photo.filter(ImageFilter.GaussianBlur(rng.uniform(0.5, 1.5)))
    return photo


def ocr_variant(name, headline, phone, rng: random.Random) -> tuple[str, float]:
    """OCR 결과 시뮬레이션."""
    r = rng.random()
    if r < 0.05:
        return "", 0.0                                   # 판독 실패
    digits = phone.replace("-", "")
    style = rng.choice(["-", " ", ".", ""])
    shown = phone.replace("-", style) if style else digits
    if rng.random() < 0.15:
        shown = shown.replace("0", "O", 1)               # 0을 O로 읽음 (정규화로 복구 가능)
    conf = rng.uniform(0.85, 0.99)
    if r < 0.15:                                         # 숫자 하나를 잘못 읽고 신뢰도도 낮음
        i = rng.choice([k for k, c in enumerate(shown) if c.isdigit()][3:])
        shown = shown[:i] + str((int(shown[i]) + rng.randint(1, 9)) % 10) + shown[i + 1:]
        conf = rng.uniform(0.45, 0.75)
    if rng.random() < 0.2:                               # 문구 한 글자 누락
        k = rng.randrange(len(headline))
        headline = headline[:k] + headline[k + 1:]
    return f"{headline}\n{name}\n{shown}", round(conf, 3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "data" / "synthetic"))
    args = ap.parse_args()
    rng = random.Random(args.seed)
    out = Path(args.out)
    (out / "images").mkdir(parents=True, exist_ok=True)

    start = datetime(2026, 9, 1, 8, 0)
    rows, site_id = [], 0
    for adv_id, (name, headline, phones, bg, fg) in enumerate(ADVERTISERS):
        n_sites = rng.randint(1, 6)
        for _ in range(n_sites):
            site_id += 1
            phone = rng.choice(phones)
            banner = render_banner(name, headline, phone, bg, fg)
            base_lat, base_lon = rng.choice(DONGS)
            lat = base_lat + rng.uniform(-0.01, 0.01)
            lon = base_lon + rng.uniform(-0.01, 0.01)
            posted = start + timedelta(days=rng.randint(0, 85), hours=rng.randint(0, 10))
            for k in range(rng.randint(1, 5)):           # 시민 여러 명이 같은 현수막 신고
                t = posted + timedelta(hours=rng.uniform(0, 96))
                fname = f"s{site_id:03d}_r{k}.jpg"
                take_photo(banner, rng).save(out / "images" / fname, quality=rng.randint(70, 90))
                text, conf = ocr_variant(name, headline, phone, rng)
                jitter = 15 / 111_000                    # GPS 오차 약 15m
                rows.append({
                    "image_file": fname,
                    "lat": round(lat + rng.uniform(-jitter, jitter), 6),
                    "lon": round(lon + rng.uniform(-jitter, jitter), 6),
                    "reported_at": t.isoformat(timespec="seconds"),
                    "ocr_text": text, "ocr_confidence": conf,
                    "true_site": site_id, "true_advertiser": adv_id,
                })
    # 같은 전봇대에 다른 업체 현수막이 함께 걸린 상황 (위치·시기는 같지만 다른 현장)
    base = rows[0]
    site_id += 1
    name, headline, phones, bg, fg = ADVERTISERS[5]
    banner = render_banner(name, headline, phones[0], bg, fg)
    for k in range(2):
        fname = f"s{site_id:03d}_r{k}.jpg"
        take_photo(banner, rng).save(out / "images" / fname, quality=85)
        text, conf = ocr_variant(name, headline, phones[0], rng)
        rows.append({"image_file": fname, "lat": base["lat"] + 0.00005, "lon": base["lon"],
                     "reported_at": base["reported_at"], "ocr_text": text, "ocr_confidence": conf,
                     "true_site": site_id, "true_advertiser": 5})

    # 철거 후 같은 자리에 다시 건 현수막 (3~6주 뒤). 일부러 OCR이 번호를 못 읽게 해서
    # 번호 없이 디자인·위치 근거만으로 업체를 찾아내는지 본다.
    first_of_site = {}
    for row in rows:
        first_of_site.setdefault(row["true_site"], row)
    for base in rng.sample(list(first_of_site.values()), 4):
        site_id += 1
        adv = base["true_advertiser"]
        name, headline, phones, bg, fg = ADVERTISERS[adv]
        banner = render_banner(name, headline, phones[0], bg, fg)
        t = datetime.fromisoformat(base["reported_at"]) + timedelta(days=rng.randint(21, 42))
        fname = f"s{site_id:03d}_r0.jpg"
        take_photo(banner, rng).save(out / "images" / fname, quality=85)
        rows.append({"image_file": fname, "lat": base["lat"] + 0.0002, "lon": base["lon"],
                     "reported_at": t.isoformat(timespec="seconds"), "ocr_text": "", "ocr_confidence": 0.0,
                     "true_site": site_id, "true_advertiser": adv})

    rows.sort(key=lambda r: r["reported_at"])
    with (out / "reports.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"신고 {len(rows)}건, 실제 현장 {site_id}곳, 광고주 {len(ADVERTISERS)}곳 -> {out}")


if __name__ == "__main__":
    main()
