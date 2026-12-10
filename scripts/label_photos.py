"""제출 자료용: 사진 위에 '촬영일시' 띠를 붙인 사본을 만든다 (원본은 건드리지 않는다).

촬영일시는 사진 파일의 EXIF 촬영 시각(DateTimeOriginal)을 그대로 쓴다. EXIF에 시각이 없는 사진은
시각을 지어내지 않고 건너뛴다. 띠는 사진 위에 '덧붙이므로' 현수막 내용을 가리지 않는다.

사용 (banner_guard 폴더에서):
  python scripts/label_photos.py data/real_daejeon2/images data/real_daejeon2/labeled
"""
import sys
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

OUT_WIDTH = 1080           # 휴대폰 신고 앱 캡처와 같은 폭 (자료에 넣기 좋은 크기)
BAR_HEIGHT = 70            # 위쪽 띠 높이 (OUT_WIDTH 기준)
FONT_SIZE = 36
FONT_CANDIDATES = [r"C:\Windows\Fonts\batang.ttc", r"C:\Windows\Fonts\malgun.ttf"]   # 바탕체, 없으면 맑은 고딕


def shot_time(im: Image.Image) -> datetime | None:
    """EXIF 원본 촬영 시각 -> 없으면 수정 시각 -> 둘 다 없으면 None."""
    exif = im.getexif()
    raw = exif.get_ifd(0x8769).get(36867) or exif.get(306)
    try:
        return datetime.strptime(raw, "%Y:%m:%d %H:%M:%S") if raw else None
    except ValueError:
        return None


def label(src: Path, dst: Path, font) -> datetime | None:
    with Image.open(src) as im:
        when = shot_time(im)          # 회전 전에 읽는다 (exif_transpose 후에도 남지만 확실하게)
        if when is None:
            return None
        photo = ImageOps.exif_transpose(im).convert("RGB")   # 휴대폰 세로 사진을 똑바로
    photo = photo.resize((OUT_WIDTH, round(photo.height * OUT_WIDTH / photo.width)), Image.LANCZOS)
    canvas = Image.new("RGB", (OUT_WIDTH, BAR_HEIGHT + photo.height), "white")
    canvas.paste(photo, (0, BAR_HEIGHT))
    text = f"촬영일시:{when:%Y/%m/%d %H:%M:%S}"
    draw = ImageDraw.Draw(canvas)
    top = (BAR_HEIGHT - (draw.textbbox((0, 0), text, font=font)[3])) // 2
    draw.text((14, top), text, fill="black", font=font)
    canvas.save(dst, quality=92)
    return when


def main(src_dir: str, out_dir: str) -> None:
    font_path = next((f for f in FONT_CANDIDATES if Path(f).exists()), None)
    if font_path is None:
        sys.exit("한글 글꼴을 찾지 못했습니다.")
    font = ImageFont.truetype(font_path, FONT_SIZE)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for src in sorted(Path(src_dir).glob("*.jpg")):
        when = label(src, out / src.name, font)
        print(f"{src.name}: {when:%Y/%m/%d %H:%M:%S}" if when else f"{src.name}: 촬영 시각 없음 -> 건너뜀")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
