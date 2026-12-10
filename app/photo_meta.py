"""신고 사진 파일 안의 촬영 위치(EXIF GPS).

시민 신고 위치는 신고 화면 지도에 보이는 자리다 (휴대폰 현재 위치로 자동 표시, 신고자가 핀을 옮겨 고칠 수 있음).
브라우저가 위치를 보내지 못했을 때만 사진의 촬영 위치를 대신 쓴다 (main.public_report).
신고 일시는 사진과 관계없이 접수 시각이다.
"""
import math

from PIL import Image

_GPS_IFD = 0x8825


def _deg(dms, ref) -> float | None:
    try:
        d, m, s = (float(x) for x in dms)
    except (TypeError, ValueError):
        return None
    v = d + m / 60 + s / 3600
    if not math.isfinite(v):                # 위치 기록을 끈 휴대폰은 NaN 을 넣기도 한다
        return None
    return -v if str(ref).strip("\x00 ").upper() in ("S", "W") else v


def read_gps(path) -> tuple[float, float] | None:
    """(위도, 경도). 없거나 믿을 수 없는 값이면 None."""
    try:
        with Image.open(path) as im:
            g = im.getexif().get_ifd(_GPS_IFD)
    except (OSError, ValueError):
        return None
    lat, lon = _deg(g.get(2), g.get(1)), _deg(g.get(4), g.get(3))
    if lat is None or lon is None or (lat == 0 and lon == 0):
        return None
    return lat, lon
