"""OCR 텍스트에서 전화번호·업체명·웹주소를 뽑아 비교 가능한 키로 만든다.

현수막의 전화번호는 '010-1234-5678', '010 1234 5678', '010.1234.5678',
'O1O-1234-5678'(OCR이 0을 O로 읽음)처럼 표기가 제각각이다.
모두 숫자만 남긴 '01012345678' 같은 정규화 키로 바꿔야 같은 번호끼리 비교할 수 있다.
"""
import os
import re
from dataclasses import dataclass

# OCR이 숫자를 문자로 잘못 읽는 대표적인 경우. 번호 후보 토큰 안에서만 적용한다.
_OCR_DIGIT_FIX = str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1", "|": "1"})

# 숫자(또는 숫자로 오인된 문자)와 구분자로 이루어진 7자 이상 덩어리.
# 공백은 스페이스·탭만 허용한다. \s 를 쓰면 줄바꿈까지 넘어가 서로 다른 줄의 번호가 붙어 버린다.
# 실사진 OCR에서는 하이픈이 '•', '·', 'ㆍ', ',' 로 읽히는 경우가 많아 구분자로 받는다.
_PHONE_TOKEN = re.compile(r"[+\dOoIl|][\dOoIl| \t\-.(),•·ㆍ]{6,}[\dOoIl|]")
# 지역번호 없이 '555-0198'처럼 쓴 동네 가게 번호 (하이픈 표기만 인정: 가격 '5,900'과 구분).
# 국번 4자리('5555-0123')는 휴대폰 번호의 앞부분이 잘려 읽힌 경우가 실사진에서 더 흔해 3자리만 받는다.
_LOCAL_NUMBER = re.compile(r"(?<![\d\-•·])([2-9]\d{2})-(\d{4})(?![\d\-])")

# 신고 지역의 기본 지역번호. 지역번호 없는 번호에 붙인다. (대전 042)
DEFAULT_AREA_CODE = os.environ.get("BG_AREA_CODE", "042")

_URL = re.compile(r"(?:https?://)?(?:www\.)?[a-z0-9\-]+(?:\.[a-z0-9\-]+)*\.(?:com|kr|net|co\.kr|org)\b[^\s]*", re.I)

# 업체명 줄에 자주 나오는 단어 (현수막 1차 범위 기준)
_BIZ_KEYWORDS = (
    "부동산", "공인중개사", "분양", "홍보관", "모델하우스", "학원", "대출", "금융", "캐피탈",
    "상사", "센터", "컨설팅", "인테리어", "이사", "헬스", "필라테스", "병원", "의원", "마트",
)


@dataclass(frozen=True)
class Phone:
    key: str    # 숫자만 남긴 정규화 키 (비교에 사용)
    kind: str   # mobile / safe(0505 안심번호) / internet / landline / rep(대표번호)
    raw: str    # OCR 원문 표기
    # 그대로는 번호가 아니어서 보정(앞쪽 잡음 숫자 제거, 지역번호 추정)으로 얻은 번호.
    # 틀렸을 가능성이 있으므로 자동 연결에 쓰지 않는다 (ocr.py 신뢰도 계산 참고).
    repaired: bool = False


def classify_digits(d: str) -> str | None:
    """숫자열이 한국 전화번호 형식이면 종류를, 아니면 None을 돌려준다."""
    n = len(d)
    # 010은 항상 11자리. 10자리는 011·016~019 옛 번호만 있다.
    # (실사진 OCR에서 '010-5555-0123'가 잘려 '010-555-5012'로 읽힌 오류를 이 규칙으로 걸러냄)
    if (d.startswith("010") and n == 11) or (d[:3] in ("011", "016", "017", "018", "019") and n in (10, 11)):
        return "mobile"
    if d.startswith("050") and n in (11, 12):      # 0505 등 안심번호
        return "safe"
    if d.startswith("070") and n == 11:
        return "internet"
    if d.startswith("02") and n in (9, 10):
        return "landline"
    if re.fullmatch(r"0(3[1-3]|4[1-4]|5[1-5]|6[1-4])\d{7,8}", d):
        return "landline"
    if re.fullmatch(r"1[5-8]\d{6}", d):              # 1588-xxxx 등 대표번호
        return "rep"
    return None


def normalize_phone(raw: str) -> str | None:
    """표기 하나를 정규화 키로 바꾼다. 전화번호가 아니면 None."""
    fixed = raw.translate(_OCR_DIGIT_FIX)
    digits = re.sub(r"\D", "", fixed)
    if fixed.strip().startswith("+82"):
        digits = "0" + digits[2:]
    return digits if classify_digits(digits) else None


def _split_token(token: str) -> list[tuple[str, str]]:
    """'010 1111 2222 0505 999 8888' 처럼 공백으로 이어진 덩어리를 번호 단위로 나눈다.
    왼쪽부터, 유효한 번호가 되는 가장 긴 조각 묶음을 차례로 떼어 낸다."""
    parts = token.split()
    out, i = [], 0
    while i < len(parts):
        for j in range(len(parts), i, -1):
            cand = " ".join(parts[i:j])
            key = normalize_phone(cand)
            if key:
                out.append((cand, key))
                i = j
                break
        else:
            i += 1
    return out


def _repair_leading_noise(token: str) -> str | None:
    """'9010•5555-0123' 처럼 전화기 아이콘 등이 숫자 1~2개로 잘못 읽혀 앞에 붙은 경우,
    앞쪽 잡음을 떼어 유효한 번호를 찾는다. 뒤쪽 잡음은 고치지 않는다
    ('010-959510123' 같은 경우 어느 숫자가 틀렸는지 알 수 없어 엉뚱한 번호가 나올 수 있음)."""
    digits = re.sub(r"\D", "", token.translate(_OCR_DIGIT_FIX))
    for cut in (1, 2):
        rest = digits[cut:]
        if rest.startswith("0") and classify_digits(rest):
            return rest
    return None


def extract_phones(text: str) -> list[Phone]:
    """텍스트 안의 전화번호를 모두 찾아 중복 없이 돌려준다.
    보정으로 얻은 번호는 repaired=True 로 표시한다. 같은 번호가 보정 없이도 읽혔으면 보정 표시를 뗀다."""
    found: dict[str, Phone] = {}

    def add(phone: Phone) -> None:
        old = found.get(phone.key)
        if old is None or (old.repaired and not phone.repaired):
            found[phone.key] = phone

    for m in _PHONE_TOKEN.finditer(text or ""):
        token = m.group(0).strip()
        # 진짜 숫자가 6개 미만이면 'Oil' 같은 단어일 가능성이 높아 버린다.
        if sum(c.isdigit() for c in token) < 6:
            continue
        parts = _split_token(token)
        for raw, key in parts:
            add(Phone(key, classify_digits(key), raw))
        if not parts and (key := _repair_leading_noise(token)):
            add(Phone(key, classify_digits(key), token, repaired=True))
    for m in _LOCAL_NUMBER.finditer(text or ""):
        if classify_digits(m.group(1) + m.group(2)):   # 1588-1234 같은 대표번호는 위에서 처리됨
            continue
        key = DEFAULT_AREA_CODE + m.group(1) + m.group(2)
        if classify_digits(key):
            add(Phone(key, "landline", m.group(0), repaired=True))
    return list(found.values())


def format_phone(key: str) -> str:
    """정규화 키를 문서에 쓸 표기로 바꾼다. 01023456789 -> 010-2345-6789"""
    kind = classify_digits(key)
    if kind == "rep":
        return f"{key[:4]}-{key[4:]}"
    if key.startswith("02"):
        return f"02-{key[2:-4]}-{key[-4:]}"
    head = 4 if kind == "safe" else 3
    return f"{key[:head]}-{key[head:-4]}-{key[-4:]}" if kind else key


def extract_urls(text: str) -> list[str]:
    return sorted({u.lower().rstrip(".,)") for u in _URL.findall(text or "")})


def link_key(value: str) -> str | None:
    """웹 주소 -> 업체 구별용 키. 'https://www.Abc.co.kr/' 와 'abc.co.kr' 를 같은 키로 만든다.
    호스트만 소문자로 바꾸고 경로는 그대로 둔다 (단축 주소 'm.site.naver.com/2l873' 은 대소문자를 구별한다).
    웹 주소가 아니면 None."""
    v = (value or "").strip()
    m = re.match(r"(?:https?://)?(?:www\.)?([^/\s?#]+)([^\s#]*)", v, re.I)
    host = m.group(1).lower() if m else ""
    if not re.search(r"\.[a-z]{2,}$", host):   # 도메인 끝이 글자여야 한다 ('010.2345.6789' 같은 번호 제외)
        return None
    path = m.group(2).rstrip("/")
    return host + path


def _name_key(name: str) -> str:
    """이름 비교용: 띄어쓰기·기호를 빼고 소문자로 ('가나피트니스 & 마바필라테스' -> '가나피트니스마바필라테스')."""
    return re.sub(r"[^0-9a-z가-힣]", "", (name or "").lower())


def representative_name(names: list[str]) -> str:
    """한 업체의 신고들에서 읽힌 업체명 표기들 중 대표 이름 하나를 고른다. 없으면 빈 문자열.

    같은 업체도 현수막마다 표기가 다르다 (실사진: '가나피트니스', '가나피트니스 다라점',
    '가나피트니스 & 마바필라테스', '가나'). 그래서 '그대로 일치하는 횟수'가 아니라
    '다른 표기와 서로 포함 관계인 신고 수'(지지 수)로 고른다 -> 여러 표기에 공통인 핵심 이름이 뽑힌다.
    동점이면 같은 이름(띄어쓰기·기호 무시)으로 나온 횟수, 그다음 긴 이름(정보가 많은 쪽).
    한계: 표기가 아예 다른 이름(한글 상호와 영문 로고 등)은 묶지 못한다 -> 담당자가 확정한다."""
    names = [n.strip() for n in names if n and len(_name_key(n)) >= 2]
    if not names:
        return ""
    keys = [_name_key(n) for n in names]

    def rank(cand: str) -> tuple:
        k = _name_key(cand)
        support = sum(1 for o in keys if k in o or o in k)
        return support, keys.count(k), names.count(cand), len(k)

    return max(dict.fromkeys(names), key=rank)


def extract_business_name(text: str) -> str:
    """업체명을 추정한다. 없으면 빈 문자열.

    '행복부동산', '바로대출센터'처럼 업체명은 보통 업종 키워드로 '끝난다'.
    '선착순 특별분양 계약금 5%' 같은 홍보 문구는 키워드를 '포함'만 하므로,
    키워드로 끝나는 줄을 우선하고, 없을 때만 포함하는 줄을 쓴다.
    """
    lines = [_PHONE_TOKEN.sub("", ln).strip(" -:·") for ln in (text or "").splitlines()]
    for ln in lines:
        if ln.endswith(_BIZ_KEYWORDS):
            return ln
    for ln in lines:
        if any(k in ln for k in _BIZ_KEYWORDS):
            return ln
    return ""
