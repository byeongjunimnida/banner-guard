"""상가정보(stores 표)로 위반 주체의 정식 상호 후보를 찾는다.

문제: 같은 업체도 현수막마다 업체명이 다르게 읽힌다
      (실사진 가나: '가나피트니스', '가나', '가나피트니스 다라점', '가나피트니스 & 마바필라테스').
방법: 이 업체 현수막이 적발된 지점 근처(STORE_MATCH_RADIUS_M)의 등록 업소 중
      읽힌 표기와 이름이 겹치는 업소를 찾아, 그 업소의 등록 상호를 후보로 올린다.
      지지 수 = 이름이 겹치는 신고 수. 많을수록, 같으면 가까울수록 앞에 둔다.
      (실데이터: 가나 표기가 있는 6장 모두 -> 107m 떨어진 '가나피트니스 다라점'이 1순위)
보조: 판독 서버가 업체명을 비운 경우(실사진 사아헬스: 큰 글씨 '기구필라테스'에 묻힌 작은 상호 줄)에는
      읽힌 표기가 없어 위 방법을 쓸 수 없다. 그때는 광고물 전체 글자 안에 근처 등록 상호가 '그대로' 들어 있는지 본다.
      짧은 상호('헬스', '필라테스')는 홍보 문구에 우연히 들어가므로 MIN_TEXT_NAME_LEN 글자 이상만 맞춘다.
한계: 등록되지 않은 업체(분양·행사 광고주, 신규 개업, 실데이터의 한별태권도)는 후보가 없다
      -> 지금처럼 신고 표기의 대표 이름을 쓰고 담당자가 확정한다.
      상가정보에는 전화번호가 없으므로 업체를 '연결'하는 근거로는 쓰지 않고 이름을 정하는 데만 쓴다.
"""
import math

from .phone import _name_key
from .similarity import haversine_m

STORE_MATCH_RADIUS_M = 1000   # 현수막은 매장에서 떨어진 길가에 건다. 너무 넓히면 다른 지점(체인점)이 끼어든다
MIN_BASE_LEN = 3              # '가나'처럼 짧은 상호는 다른 이름 안에 우연히 들어가므로 '포함하는 쪽'으로는 맞추지 않는다
MIN_TEXT_NAME_LEN = 5         # 전체 글자에서 찾을 때의 최소 상호 길이 (기호·띄어쓰기 뺀 글자 수, '한별태권도' = 5)


def store_display_name(name: str, branch: str) -> str:
    """'가나피트니스' + '다라점' -> '가나피트니스 다라점'. 지점명이 상호에 이미 있으면 붙이지 않는다."""
    if branch and _name_key(branch) not in _name_key(name):
        return f"{name} {branch}"
    return name


def _matches(variant_key: str, base_key: str, full_key: str) -> bool:
    """읽힌 표기와 등록 상호가 같은 업체 이름인가.
    - 표기가 등록 상호(지점명 포함) 안에 들어 있다: '가나피트니스' ⊂ '가나피트니스다라점'
    - 등록 상호가 표기 안에 들어 있다: '가나피트니스' ⊂ '가나피트니스마바필라테스' (다른 글자까지 읽힌 경우)"""
    return variant_key in full_key or (len(base_key) >= MIN_BASE_LEN and base_key in variant_key)


def _in_text(text_key: str, base_key: str, full_key: str) -> bool:
    """광고물 전체 글자 안에 등록 상호가 그대로 들어 있는가 (업체명을 못 읽었을 때의 보조 방법)."""
    return len(base_key) >= MIN_TEXT_NAME_LEN and base_key in text_key


def official_name_candidates(conn, names: list[str], points: list[tuple[float, float]], limit: int = 3,
                             texts: list[str] = ()) -> list[dict]:
    """읽힌 표기들(names, 신고 1건당 1개)과 적발 지점들(points)로 등록 업소 후보를 찾는다.
    표기로 못 찾으면 광고물 전체 글자(texts, 신고 1건당 1개)에서 찾는다."""
    if not points:
        return []
    # 위경도 사각형으로 먼저 거른다 (위도 1도 ≈ 111km, 대전 위도에서 경도 1도 ≈ 89km)
    dlat = STORE_MATCH_RADIUS_M / 111_000
    dlon = STORE_MATCH_RADIUS_M / (111_000 * math.cos(math.radians(points[0][0])))
    lats, lons = [p[0] for p in points], [p[1] for p in points]
    rows = conn.execute("""SELECT * FROM stores WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?""",
                        (min(lats) - dlat, max(lats) + dlat, min(lons) - dlon, max(lons) + dlon)).fetchall()
    name_keys = [k for k in (_name_key(n) for n in names) if len(k) >= 2]
    found = _search(rows, name_keys, _matches, points) if name_keys else []
    if not found and texts:
        found = _search(rows, [_name_key(t) for t in texts if t], _in_text, points)
    return found[:limit]


def _search(rows, keys: list[str], match, points) -> list[dict]:
    """근처 업소(rows) 중 keys 와 match 되는 업소. 지지 수(맞는 신고 수)가 많고 가까운 순."""
    found = {}
    for s in rows:
        base_key, full_key = _name_key(s["name"]), _name_key(s["name"] + s["branch"])
        support = sum(match(k, base_key, full_key) for k in keys)
        if not support:
            continue
        dist = min(haversine_m(s["lat"], s["lon"], lat, lon) for lat, lon in points)
        if dist > STORE_MATCH_RADIUS_M:
            continue
        display = store_display_name(s["name"], s["branch"])
        # 같은 이름이 업종별로 두 번 등록된 경우(헬스장·필라테스 등) 하나로 본다
        prev = found.get(display)
        if prev is None or dist < prev["distance_m"]:
            found[display] = {"name": display, "category": s["category"], "address": s["address"],
                              "distance_m": round(dist), "support": support, "of": len(keys)}
    return sorted(found.values(), key=lambda c: (-c["support"], c["distance_m"]))
