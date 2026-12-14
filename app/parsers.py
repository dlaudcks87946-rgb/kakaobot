from __future__ import annotations

import re
from dataclasses import dataclass

FIXED_GAME_COMMANDS: dict[str, str] = {
    "/오버워치": "오버워치",
    "/롤": "롤",
    "/배그": "배그",
    "/발로란트": "발로란트",
}

GAME_ALIASES: dict[str, str] = {
    "오버워치": "오버워치",
    "옵치": "오버워치",
    "롤": "롤",
    "배그": "배그",
    "발로란트": "발로란트",
    "발로": "발로란트",
}

OVERWATCH_TEMPLATE = (
    "⌚️ 오버워치 ⌚️\n"
    "☑️ 특이사항 : \n"
    "⏰ 시간 : \n"
    "1. \n2. \n3. \n4. \n5. \n6."
)

LOL_TEMPLATE = (
    "⚔️ 롤 ⚔️\n"
    "☑️ 특이사항 : 증바람 / 칼바람 / 협곡 / 롤체\n"
    "⏰ 시간 :\n"
    "1. \n2. \n3. \n4. \n5."
)

PUBG_TEMPLATE = (
    "🪖 배그 🪖\n"
    "☑️ 특이사항 : 즐겜 or 빡겜\n"
    "⏰ 시간 : \n"
    "1. \n2. \n3. \n4."
)

VALORANT_TEMPLATE = (
    "🦶🏻 발로란트 🦶🏻\n"
    "☑️ 특이사항 : \n"
    "⏰ 시간 : \n"
    "1. \n2. \n3. \n4. \n5."
)

STEAM_TEMPLATE = (
    "🎮 스팀 🎮\n"
    "🕹️ 게임이름 : \n"
    "☑️ 특이사항 : \n"
    "⏰ 시간 : \n"
    "1. \n"
    "2. \n"
    "3. \n"
    "4. \n"
    "대기 -"
)

ETC_TEMPLATE = (
    "🕹️기타 🕹️\n"
    "🎯게임 이름 :\n"
    "☑️ 특이사항 : \n"
    "⏰ 시간 : \n"
    "1. \n"
    "2. \n"
    "3. \n"
    "4."
)

COMMAND_TEMPLATES: dict[str, str] = {
    "/오버워치": OVERWATCH_TEMPLATE,
    "/롤": LOL_TEMPLATE,
    "/배그": PUBG_TEMPLATE,
    "/발로란트": VALORANT_TEMPLATE,
    "/스팀": STEAM_TEMPLATE,
    "/기타": ETC_TEMPLATE,
}

# 양식 내 "게임이름 :" / "게임 이름 :" 뒤의 게임명을 추출 (줄바꿈은 넘기지 않음)
_GAME_NAME_LINE_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:🕹️?|🎯)?[ \t]*게임[ \t]*이름[ \t]*[:：][ \t]*([^\r\n]*)",
    re.MULTILINE,
)

_NOTE_LINE_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:☑️|☑)?[ \t]*특이사항[ \t]*[:：][ \t]*([^\r\n]*)",
    re.MULTILINE,
)

_TIME_LINE_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:⏰)?[ \t]*시간[ \t]*[:：][ \t]*([^\r\n]*)",
    re.MULTILINE,
)

# 1. 철수 / 2. 영희 ... (최대 10번 슬롯까지 지원)
_SLOT_LINE_RE = re.compile(r"^[ \t]*(\d{1,2})\.[ \t]*(.*)$")

# 대기 - 철수, 영희 / 대기 : 철수
_WAITLIST_LINE_RE = re.compile(r"^[ \t]*대기[ \t]*[-:：][ \t]*(.*)$")

# 빈 칸이나 의미 없는 기호만 있는 경우 필터링
_EMPTY_PLACEHOLDER_RE = re.compile(r"^[\s\-_~.·•,/()\[\]]*$")

# 쫑 / ㅉ 종료 신호 판별 (단, 'ㅉㅉ' 같은 감탄사는 제외)
_JJONG_EXACT_RE = re.compile(r"^(?:쫑+[요용용~!.ㅋㅎ남났어습니니다]*|ㅉ[!.~\s]*)$")
_JJONG_WITH_HINT_RE = re.compile(r"^(.+?)\s+(?:쫑+[요용~!.ㅋㅎ남났어습니니다]*|ㅉ[!.~\s]*)$")
_JJONG_PREFIX_RE = re.compile(r"^(?:쫑|ㅉ)\s+(.+)$")


@dataclass(frozen=True)
class ParsedGame:
    category: str  # "고정" | "스팀" | "기타"
    game_name: str


@dataclass(frozen=True)
class ParsedPartyForm:
    category: str  # "고정" | "스팀" | "기타"
    game_name: str
    note: str
    time_text: str
    players: list[str]
    waitlist: list[str]


@dataclass(frozen=True)
class ParsedEndSignal:
    raw_text: str
    game_hint: str | None  # 예: "롤 쫑" -> "롤", 단독 "쫑"/"ㅉ" -> None


def _clean_text(raw: str, max_len: int = 60) -> str | None:
    cleaned = re.sub(r"[ \t]+", " ", (raw or "").strip())
    if not cleaned or _EMPTY_PLACEHOLDER_RE.match(cleaned):
        return None
    return cleaned[:max_len]


def _parse_waitlist_names(raw: str) -> list[str]:
    cleaned = _clean_text(raw, max_len=200)
    if not cleaned:
        return []
    parts = re.split(r"[,/]+", cleaned)
    result: list[str] = []
    for p in parts:
        name = _clean_text(p, max_len=60)
        if name and name not in result:
            result.append(name)
    return result


def parse_party_form(msg: str) -> ParsedPartyForm | None:
    """
    6가지 구인 양식(오버워치, 롤, 배그, 발로란트, 스팀, 기타)을 파싱해
    게임명, 특이사항, 시간, 참여자 명단(1~N번), 대기 명단을 추출합니다.
    - 번호 슬롯('1.')이 없는 일반 채팅은 None 반환
    - 스팀/기타 양식에서 게임이름이 비어 있으면 None 반환
    - 참여자(1~N번)와 대기 명단이 모두 비어 있는 빈 양식은 None 반환
    """
    text = (msg or "").strip()
    if not text:
        return None

    lines = [line.rstrip() for line in text.splitlines()]
    if len(lines) < 3:
        return None

    first_line = lines[0].strip()

    # 번호 슬롯(1. ...)이 최소 1개는 있어야 양식으로 인정
    players: list[str] = []
    waitlist: list[str] = []
    has_slot_line = False

    for line in lines[1:]:
        slot_m = _SLOT_LINE_RE.match(line)
        if slot_m:
            has_slot_line = True
            name = _clean_text(slot_m.group(2), max_len=60)
            if name and name not in players:
                players.append(name)
            continue

        wait_m = _WAITLIST_LINE_RE.match(line)
        if wait_m:
            for wn in _parse_waitlist_names(wait_m.group(1)):
                if wn not in waitlist:
                    waitlist.append(wn)

    if not has_slot_line:
        return None

    # 양식 헤더/카테고리 판별
    category: str | None = None
    game_name: str | None = None

    if "오버워치" in first_line or "⌚" in first_line:
        category, game_name = "고정", "오버워치"
    elif "롤" in first_line or "⚔" in first_line:
        category, game_name = "고정", "롤"
    elif "배그" in first_line or "🪖" in first_line:
        category, game_name = "고정", "배그"
    elif "발로란트" in first_line or "🦶" in first_line:
        category, game_name = "고정", "발로란트"
    elif ("🎮" in first_line and "스팀" in first_line) or ("스팀" in first_line):
        category = "스팀"
        gm = _GAME_NAME_LINE_RE.search(text)
        game_name = _clean_text(gm.group(1)) if gm else None
    elif "기타" in first_line or "🎯" in text:
        category = "기타"
        gm = _GAME_NAME_LINE_RE.search(text)
        game_name = _clean_text(gm.group(1)) if gm else None
    else:
        # 헤더가 살짝 잘렸더라도 게임이름 줄이 있으면 스팀/기타로 판별
        gm = _GAME_NAME_LINE_RE.search(text)
        if gm:
            category = "기타" if "🎯" in text else "스팀"
            game_name = _clean_text(gm.group(1))

    if not category or not game_name:
        return None

    # 참여자와 대기 인원이 모두 비어있는 '빈 양식'은 파티로 생성하지 않음
    if not players and not waitlist:
        return None

    note_m = _NOTE_LINE_RE.search(text)
    time_m = _TIME_LINE_RE.search(text)
    note = _clean_text(note_m.group(1), max_len=200) or "" if note_m else ""
    time_text = _clean_text(time_m.group(1), max_len=100) or "" if time_m else ""

    return ParsedPartyForm(
        category=category,
        game_name=game_name,
        note=note,
        time_text=time_text,
        players=players,
        waitlist=waitlist,
    )


def parse_party_end_signal(msg: str) -> ParsedEndSignal | None:
    """
    '쫑', 'ㅉ', '롤 쫑', '오버워치 ㅉ', '리썰 쫑' 등 파티 종료(쫑) 신호를 인식합니다.
    (단, 'ㅉㅉ' 같은 감탄사나 일반 긴 문장은 오인식하지 않도록 제한)
    """
    text = (msg or "").strip()
    if not text:
        return None

    # 카톡 답글 알림에 "OOO에게 답장\n쫑"처럼 여러 줄이 들어오는 경우 마지막 줄을 우선 확인
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    candidate = lines[-1] if len(lines) <= 3 else text
    if len(candidate) > 40:
        return None

    if _JJONG_EXACT_RE.match(candidate):
        return ParsedEndSignal(raw_text=candidate, game_hint=None)

    m_hint = _JJONG_WITH_HINT_RE.match(candidate)
    if m_hint:
        raw_hint = m_hint.group(1).strip()
        # "파티 쫑", "방 쫑", "이거 쫑" 같은 일반어는 게임 힌트 없이 처리
        if raw_hint in {"파티", "방", "그룹", "이거", "여기", "다", "완전", "방금"}:
            return ParsedEndSignal(raw_text=candidate, game_hint=None)
        canonical = GAME_ALIASES.get(raw_hint, raw_hint)
        return ParsedEndSignal(raw_text=candidate, game_hint=canonical)

    m_pref = _JJONG_PREFIX_RE.match(candidate)
    if m_pref:
        raw_hint = m_pref.group(1).strip()
        canonical = GAME_ALIASES.get(raw_hint, raw_hint)
        return ParsedEndSignal(raw_text=candidate, game_hint=canonical)

    return None


def parse_game_from_message(msg: str) -> ParsedGame | None:
    """
    구인방 메시지에서 기록할 게임명을 추출합니다.
    1) /오버워치, /롤, /배그, /발로란트 명령어 -> 고정 게임명으로 기록
    2) /스팀 <게임명>, /기타 <게임명> -> 뒤의 게임명으로 기록 (단독 /스팀, /기타는 기록 안 함)
    3) 6종 구인 양식(참여자 작성됨) -> 해당 게임명 기록
    4) 스팀/기타 양식(게임이름만 채워진 경우 포함) -> 게임이름 옆 텍스트 기록
    """
    text = (msg or "").strip()
    if not text:
        return None

    first_line = text.splitlines()[0].strip()

    # 1. 고정 게임 명령어
    for cmd, canonical_name in FIXED_GAME_COMMANDS.items():
        if first_line == cmd or first_line.startswith(cmd + " "):
            return ParsedGame(category="고정", game_name=canonical_name)

    # 2. /스팀, /기타 직접 한 줄 입력 (단독 /스팀, /기타는 무시)
    for prefix, category in (("/스팀", "스팀"), ("/기타", "기타")):
        if first_line == prefix:
            return None
        if first_line.startswith(prefix + " "):
            candidate = _clean_text(first_line[len(prefix) :])
            if candidate:
                return ParsedGame(category=category, game_name=candidate)
            return None

    # 3. 6종 구인 파티 양식 (참여자가 1명 이상 적힌 경우)
    party_form = parse_party_form(text)
    if party_form is not None:
        return ParsedGame(category=party_form.category, game_name=party_form.game_name)

    # 4. 스팀/기타 양식에 게임이름은 채웠지만 1번 명단은 아직 비운 경우도 게임 기록 유지
    is_steam_form = ("🎮" in text and "스팀" in text) or ("🕹" in text and "게임이름" in text)
    is_etc_form = ("기타" in first_line) or ("🎯" in text and "게임" in text)
    match = _GAME_NAME_LINE_RE.search(text)
    if match and (is_steam_form or is_etc_form):
        game_name = _clean_text(match.group(1))
        if not game_name:
            return None
        category = "기타" if (is_etc_form and not ("🎮" in first_line and "스팀" in first_line)) else "스팀"
        return ParsedGame(category=category, game_name=game_name)

    return None


def get_template_for_command(msg: str) -> str | None:
    """단독 명령어(/오버워치, /롤, /배그, /발로란트, /스팀, /기타)일 때 빈 양식 반환"""
    text = (msg or "").strip()
    return COMMAND_TEMPLATES.get(text)
