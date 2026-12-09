"""Deterministic YouTube commands and verified receipts from Aside."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
import unicodedata
from urllib.parse import parse_qs, urlencode, urlsplit


_SCRIPT = Path(__file__).with_name("media_script.js")
_HOME_URL = "https://www.youtube.com/"
_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com"}
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_TARGET_FIELDS = ("targetId", "url", "videoId")
_MAX_SEEK = 300
_MAX_QUERY = 240
_SELECTION_TTL = 120
_PAGE_SIZE = 8
_MAX_OPTIONS = 40
_MAX_STATE_SIZE = 262_144
_MAX_RECEIPT_SIZE = 262_144
_RECEIPT_PREFIX = "ATTICUS_MEDIA_RECEIPT_V1 "
_TRANSPORT_NOTICES = frozenset({
    "[system] last tab detached from this session; the original browser tab remains open and is still "
    "listed in `listBrowserTabs()`, so attaching and closing it again only detaches it again. "
    "`page` is now null. call openTab(url) to open a new one.",
    "[system] no current open tabs in this session.",
})
_PAGE_MOVES = {"다음 목록": 1, "이전 목록": -1}
_UNVERIFIED = "Aside에서 유튜브 동작을 확인할 수 없어요."
_PLAYER_UNAVAILABLE = "유튜브 플레이어 상태를 확인할 수 없어요."
_CLEANUP_FAILED = "Aside 탭 연결을 해제하지 못했어요."
_LIST_STOPPED = "Aside 탭 연결을 해제하지 못해 유튜브 요청을 중단했어요."
_REJECTED = "유튜브 동작을 실행하지 않았어요. 원하는 동작 하나를 말해 주세요."
_UNRECOGNIZED = "요청을 이해하지 못해 유튜브 동작을 실행하지 않았어요. “유튜브 재생해 줘”처럼 말해 주세요."
_TAB_NOT_CONFIRMED = "탭 번호를 확인할 수 없어요. 유튜브 요청을 다시 말해 주세요."
_NO_VIDEOS = "Aside에 열린 유튜브 영상 탭이 없어요."


class Action(str, Enum):
    OPEN = "open"
    SEARCH = "search"
    PAUSE = "pause"
    PLAY = "play"
    MUTE = "mute"
    UNMUTE = "unmute"
    VOLUME = "volume"
    SEEK = "seek"
    STATUS = "status"
    INVALID = "invalid"
    REJECT = "reject"


@dataclass(frozen=True)
class Command:
    action: Action
    value: str | int | None = None


@dataclass(frozen=True)
class _TabReference:
    number: int
    explicit_tab: bool
    locative: bool
    operation: str | None
    conflicting_numbers: bool


_PLAYER_ACTIONS = {
    Action.PAUSE, Action.PLAY, Action.MUTE, Action.UNMUTE, Action.VOLUME, Action.SEEK, Action.STATUS,
}

_YOUTUBE = r"(?:유튜브|(?<![A-Za-z0-9_])you ?tube(?![A-Za-z0-9_]))"
_YOUTUBE_MENTION = re.compile(_YOUTUBE, re.IGNORECASE)
_UNSUPPORTED_YOUTUBE = Command(Action.INVALID, _UNRECOGNIZED)
_TAB_CHOICE_NEEDED = Command(
    Action.INVALID, "선택할 유튜브 탭 목록이 없어요. 유튜브 요청을 먼저 말해 주세요.",
)
_AMBIGUOUS_TAB_CHOICE = Command(
    Action.INVALID, "탭 번호와 영상 제목을 구분할 수 없어 동작을 실행하지 않았어요. 유튜브 요청을 다시 말해 주세요.",
)
_PREFIX = rf"(?:{_YOUTUBE}(?:에서|의|를)?\s*)?"
_CURRENT_TARGET = re.compile(
    rf"^(?:(?:지금|현재)\s+)?(?:(?:듣고|보고)\s+(?:있는|있던)|열려\s+있는)\s+(?={_YOUTUBE}|영상)",
    re.IGNORECASE,
)
_PLEASE = r"(?:\s*(?:줘요?|주세요|주십시오))?"
_DO = rf"(?:\s*(?:해|하세요|해요){_PLEASE})?"
_OPEN = rf"(?:열어{_PLEASE}|열기|켜{_PLEASE})"
_SEARCH = rf"검색(?:\s*만)?(?:을)?{_DO}"
_STATE_CHANGE = rf"(?:\s*(?:상태|모드))?\s*(?:으로|로)\s*(?:바꿔{_PLEASE}|전환{_DO})"
_TEXT_ACTIONS = (
    (Action.OPEN, rf"{_YOUTUBE}(?:를)?\s*{_OPEN}|open (?:youtube|you tube)"),
    (Action.PAUSE, rf"{_PREFIX}(?:영상(?:을)?\s*)?"
                   rf"(?:멈춰{_PLEASE}|일시\s*정지{_DO}|(?:일시\s*)?정지{_STATE_CHANGE})"
                   r"|pause (?:youtube|the video)"),
    (Action.PLAY, rf"{_PREFIX}(?:영상(?:을)?\s*)?(?:계속\s*|다시\s*)?"
                  rf"(?:재생(?:{_DO}|{_STATE_CHANGE})|틀어{_PLEASE}|재개{_DO})"
                  r"|(?:play|resume) (?:youtube|the video)"),
    (Action.MUTE, rf"{_PREFIX}(?:영상(?:의)?\s*)?(?:소리(?:를)?\s*꺼{_PLEASE}|음소거{_DO})"
                  r"|mute (?:youtube|the video)"),
    (Action.UNMUTE, rf"{_PREFIX}(?:영상(?:의)?\s*)?(?:소리(?:를)?\s*(?:다시\s*)?켜{_PLEASE}"
                    rf"|음소거\s*해제{_DO})|unmute (?:youtube|the video)"),
    (Action.STATUS, rf"{_PREFIX}(?:지금\s*)?(?:뭐|무슨\s*영상(?:이)?)\s*(?:틀어져|재생되고|나오고)"
                    r"\s*있(?:어|어요|니)"
                    rf"|{_PREFIX}(?:현재\s*|지금\s*)?(?:영상(?:의)?\s*)?제목(?:을)?\s*알려{_PLEASE}"
                    r"|what(?:'s| is) playing on youtube"),
)
_MEDIA_CONTEXT = re.compile(
    rf"{_YOUTUBE}|영상|재생|일시\s*정지|정지\s*(?:상태|모드|으로|로)|멈추|볼륨|음량|소리|음소거|"
    r"\d+\s*초|\b(?:pause|resume|mute|volume|seek)\b", re.IGNORECASE,
)
_NEGATIVE = re.compile(
    r"(?:하지|열지|켜지|끄지|틀지|멈추지|가지|올리지|내리지|바꾸지)\s*말?"
    r"(?:마|말|아|아요|아줘)|\b(?:안|못)\s*(?:해|열어|틀어|멈춰|꺼|켜|바꿔|전환)"
    r"|\b(?:do not|don't|never)\b", re.IGNORECASE,
)
_SEARCH_QUERY = re.compile(rf"{_YOUTUBE}(?:에서|에)\s+(.+?)\s*{_SEARCH}", re.IGNORECASE)
_VOLUME = re.compile(
    rf"{_PREFIX}(?:볼륨|음량)(?:을)?\s*([+\-−]?[\d가-힣.]+)\s*(?:%|퍼센트|프로)"
    rf"(?:로)?\s*(?:(?:설정|조절|맞춰){_DO}{_PLEASE}|해{_PLEASE})?", re.IGNORECASE,
)
_SEEK = re.compile(
    rf"{_PREFIX}(?:영상(?:을)?\s*)?([+\-−]?[\d가-힣.]+)\s*초\s*(앞으로|뒤로)"
    rf"(?:\s*(?:가|이동{_DO}|돌려){_PLEASE})?", re.IGNORECASE,
)
_NUMERALS = {
    "영": 0, "공": 0, "일": 1, "이": 2, "삼": 3, "사": 4, "오": 5, "육": 6,
    "칠": 7, "팔": 8, "구": 9, "하나": 1, "한": 1, "첫": 1, "첫째": 1, "둘": 2,
    "두": 2, "둘째": 2, "셋": 3, "세": 3, "셋째": 3, "넷": 4, "네": 4, "넷째": 4,
    "다섯": 5, "여섯": 6, "일곱": 7, "여덟": 8, "아홉": 9, "열": 10, "스물": 20,
    "서른": 30, "마흔": 40, "쉰": 50, "예순": 60, "일흔": 70, "여든": 80, "아흔": 90,
}
_SINO_DIGITS = "일이삼사오육칠팔구"
_ORDINAL = r"([0-9]{1,4}|[가-힣]{1,4})\s*번(?:째)?"
_PURE_ORDINAL_CHOICE = re.compile(rf"{_ORDINAL}(?:\s*탭(?:을)?)?(?:\s*(?:선택|으로|로|영상))?{_DO}")
_SELECTION_SCOPE = re.compile(rf"^{_YOUTUBE}(?:에서|의)?(?:\s+|(?=[0-9]))", re.IGNORECASE)
_TAB_FOLLOW_UP = re.compile(
    rf"{_ORDINAL}(?:\s+{_ORDINAL}(?=\s*탭))?"
    r"(?:\s*(탭)(?:(\s*에\s*있는)|을|에서|의|으로|로)?)?(?:\s+(.+))?",
)


def _clean(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split()).strip(" .?!,。！？")


def _spoken_number(text: str) -> int | None:
    if re.fullmatch(r"[0-9]{1,4}", text):
        return int(text)
    if text in _NUMERALS:
        return _NUMERALS[text]
    match = re.fullmatch(
        rf"(?:([{_SINO_DIGITS}]?)백)?(?:([{_SINO_DIGITS}]?)십)?([{_SINO_DIGITS}])?", text,
    )
    if not match or not text:
        return None
    result = 0
    for digit, scale in zip(match.groups(), (100, 10, 1)):
        if digit is not None:
            result += (_NUMERALS[digit] if digit else 1) * scale
    return result


def _tab_reference(text):
    match = _TAB_FOLLOW_UP.fullmatch(text)
    if match is None:
        return None
    original, repeated, tab, locative, operation = match.groups()
    number = _spoken_number(original)
    if number is None:
        return None
    return _TabReference(number, bool(tab), bool(locative), operation,
                         bool(repeated) and number != _spoken_number(repeated))


def _tab_command(reference):
    if reference.conflicting_numbers or (reference.locative and not reference.operation):
        return Command(Action.REJECT)
    if reference.operation is None:
        return None
    command = parse_command(reference.operation)
    return command if command and command.action in _PLAYER_ACTIONS else Command(Action.REJECT)


def _search_term(text):
    text = text.strip()
    if len(text) > 1 and text[-1] in "을를":
        previous = text[-2]
        if "가" <= previous <= "힣":
            has_final = (ord(previous) - ord("가")) % 28 != 0
            if has_final == (text[-1] == "을"):
                return text[:-1]
        if previous.isascii() and previous.isalnum():
            return text[:-1]
    return text


def parse_command(text: str) -> Command | None:
    """Parse complete, explicit requests without touching browser or state."""
    text = _clean(text)
    if _MEDIA_CONTEXT.search(text) and _NEGATIVE.search(text):
        return Command(Action.REJECT)
    reference = _tab_reference(_SELECTION_SCOPE.sub("", text, count=1))
    if reference and reference.explicit_tab:
        return _TAB_CHOICE_NEEDED

    korean_search = _SEARCH_QUERY.fullmatch(text)
    english_search = re.fullmatch(r"search (?:youtube|you tube) for (.+)", text, re.IGNORECASE)
    if korean_search or english_search:
        query = _search_term(korean_search[1]) if korean_search else english_search[1]
        if query and len(query) <= _MAX_QUERY and all(char.isprintable() for char in query):
            return Command(Action.SEARCH, query)
        return Command(Action.INVALID, "유튜브 검색어를 짧게 말해 주세요.")
    if re.search(rf"{_YOUTUBE}.*검색.*(?:그리고|하고).*(?:멈춰|정지|재생|틀어|음소거)", text, re.IGNORECASE):
        return Command(Action.REJECT)

    control = _CURRENT_TARGET.sub("", text, count=1)
    for action, pattern in _TEXT_ACTIONS:
        if re.fullmatch(pattern, control if action in _PLAYER_ACTIONS else text, re.IGNORECASE):
            return Command(action)
    volume = _VOLUME.fullmatch(text)
    if volume:
        value = _spoken_number(volume[1])
        if value is not None and 0 <= value <= 100:
            return Command(Action.VOLUME, value)
        return Command(Action.INVALID, "영상 볼륨은 0에서 100퍼센트 사이로 말해 주세요.")
    seek = _SEEK.fullmatch(text)
    if seek:
        value = _spoken_number(seek[1])
        if value is not None and 1 <= value <= _MAX_SEEK:
            return Command(Action.SEEK, value if seek[2] == "앞으로" else -value)
        return Command(Action.INVALID, f"이동할 시간을 1초에서 {_MAX_SEEK}초 사이로 말해 주세요.")
    if _YOUTUBE_MENTION.search(text):
        return _UNSUPPORTED_YOUTUBE
    return None


def _youtube_url(url):
    if not isinstance(url, str) or len(url) > 4096 or not url.startswith("https://"):
        return None
    try:
        parsed = urlsplit(url)
        if parsed.netloc in _HOSTS and all(char.isprintable() and not char.isspace() for char in url):
            return parsed
    except ValueError:
        pass
    return None


def _identity(video):
    if not isinstance(video, dict):
        return None
    target_id, url, video_id = (video.get(key) for key in _TARGET_FIELDS)
    if not isinstance(target_id, str) or not target_id or len(target_id) > 128:
        return None
    parsed = _youtube_url(url)
    if not parsed or not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
        return None
    if parsed.path == "/watch":
        if parse_qs(parsed.query).get("v") != [video_id]:
            return None
    elif parsed.path not in {f"/shorts/{video_id}", f"/live/{video_id}", f"/embed/{video_id}"}:
        return None
    return {key: video[key] for key in _TARGET_FIELDS}


def _number(value, lower=0, upper=1_000_000_000):
    return type(value) in (int, float) and lower <= value <= upper


def _player_state(video):
    return (
        isinstance(video, dict)
        and type(video.get("paused")) is bool
        and type(video.get("muted")) is bool
        and _number(video.get("volume"), upper=1)
        and _number(video.get("currentTime"))
        and (video.get("duration") is None or _number(video.get("duration")))
    )


def _title(video):
    title = video.get("title")
    title = " ".join(title.split()) if isinstance(title, str) else ""
    return "".join(char for char in title if char.isprintable())[:180] or "제목 확인 불가"


def _selection_request(text, choices):
    """Resolve a page or match indices with an optional new player command."""
    text = _SELECTION_SCOPE.sub("", _clean(text), count=1)
    if text in _PAGE_MOVES:
        return text
    explicit_title = re.fullmatch(rf"(.+?)\s*선택{_DO}", text)
    name = _clean(explicit_title[1] if explicit_title else text).casefold()
    keys = [_clean(_title(video)).casefold() for video in choices]
    exact = [index for index, key in enumerate(keys) if name == key]

    def indices(number):
        return [number - 1] if 1 <= number <= len(choices) else []

    def numbered_selection(number):
        selected = indices(number)
        if exact and selected != exact:
            return [], _AMBIGUOUS_TAB_CHOICE
        return selected, None

    pure = _PURE_ORDINAL_CHOICE.fullmatch(text)
    if pure:
        number = _spoken_number(pure[1])
        if number is not None:
            return numbered_selection(number)
    if text in {"첫째", "둘째", "셋째", "넷째"}:
        return numbered_selection(_NUMERALS[text])

    if explicit_title and len(name) >= 2:
        named = exact or [index for index, key in enumerate(keys) if name in key]
        if named:
            return named, None

    reference = _tab_reference(text)
    if reference:
        command = _tab_command(reference)
        if command is None:
            return numbered_selection(reference.number)
        if command.action in _PLAYER_ACTIONS:
            return ([], _AMBIGUOUS_TAB_CHOICE) if exact else (indices(reference.number), command)
        if reference.explicit_tab or (not exact and _MEDIA_CONTEXT.search(reference.operation or "")):
            return [], command

    return (exact, None) if exact else None


def _saved_command(value):
    if not isinstance(value, dict):
        return None
    try:
        action = Action(value.get("action"))
    except (TypeError, ValueError):
        return None
    arg = value.get("value")
    if action == Action.VOLUME and type(arg) is int and 0 <= arg <= 100:
        return Command(action, arg)
    if action == Action.SEEK and type(arg) is int and 1 <= abs(arg) <= _MAX_SEEK:
        return Command(action, arg)
    if action in _PLAYER_ACTIONS - {Action.VOLUME, Action.SEEK} and arg is None:
        return Command(action)
    return None


def _pending(state):
    entry = state.get("pending")
    if not isinstance(entry, dict):
        return None
    now = time.time()
    if not _number(entry.get("expires"), now, now + _SELECTION_TTL):
        return None
    command = _saved_command(entry.get("command"))
    choices = entry.get("choices")
    page = entry.get("page", 0)
    if not command or not isinstance(choices, list) or not 1 < len(choices) <= _MAX_OPTIONS:
        return None
    if type(page) is not int or not 0 <= page <= (len(choices) - 1) // _PAGE_SIZE:
        return None
    return (command, choices, page) if all(_identity(video) for video in choices) else None


def _read_json(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                return {}
            raw = source.read(_MAX_STATE_SIZE + 1)
        data = json.loads(raw) if len(raw) <= _MAX_STATE_SIZE else None
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _write_json(path, state):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".media-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as destination:
            json.dump(state, destination)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate media transport JSON key")
        result[key] = value
    return result


def _transport_failed(result):
    return result.get("error") is not None or result.get("isError", False) is not False


def _receipt_object(result):
    if not isinstance(result, dict) or set(result) != {"atticusMedia"}:
        return None
    receipt = result["atticusMedia"]
    if not isinstance(receipt, dict) or receipt.get("isError", False) is not False:
        return None
    if receipt.get("ok") is True and receipt.get("error") is not None:
        return None
    return receipt


def _receipt(stdout):
    if not isinstance(stdout, str) or len(stdout) > _MAX_RECEIPT_SIZE:
        return None
    try:
        result = json.loads(stdout, object_pairs_hook=_unique_json_object)
        if not isinstance(result, dict) or _transport_failed(result):
            return None
        if "run" in result:
            if "content" in result or "atticusMedia" in result:
                return None
            result = result["run"]
            if not isinstance(result, dict) or _transport_failed(result) or "atticusMedia" in result:
                return None
        elif "content" not in result:
            return _receipt_object(result)
        if "atticusMedia" in result:
            return None
        content = result.get("content")
        if not isinstance(content, list) or not content:
            return None
        receipts = []
        for item in content:
            if (not isinstance(item, dict) or _transport_failed(item)
                    or item.get("type") != "text" or not isinstance(item.get("text"), str)):
                return None
            for line in item["text"].splitlines():
                line = line.strip()
                if not line or line in _TRANSPORT_NOTICES:
                    continue
                if line.startswith(_RECEIPT_PREFIX):
                    line = line[len(_RECEIPT_PREFIX):]
                # Legacy single JSON receipts remain readable. Every other line
                # must be one of the known notices above; never scrape a JSON
                # object from arbitrary console text or choose among receipts.
                receipt = _receipt_object(json.loads(line, object_pairs_hook=_unique_json_object))
                if receipt is None or receipts:
                    return None
                receipts.append(receipt)
        return receipts[0] if receipts else None
    except (ValueError, TypeError, RecursionError):
        return None


class AsideMedia:
    def __init__(self, transport=None, state_path=None):
        root = Path(os.environ.get("ATTICUS_DIR") or Path.home() / ".config" / "atticus")
        self.state_path = Path(state_path) if state_path is not None else root / "assistant" / "media.json"
        self.transport = transport if transport is not None else subprocess.run

    def recognizes(self, text: str) -> bool:
        if parse_command(text) is not None:
            return True
        pending = _pending(_read_json(self.state_path))
        return pending is not None and _selection_request(text, pending[1]) is not None

    def _request(self, request):
        # Aside takes a code argv. The only variable portion is an encoded JSON
        # string consumed by a fixed bootstrap, separate from the static program.
        try:
            payload = json.dumps(json.dumps(request, ensure_ascii=True))
            script = f"const request = JSON.parse({payload});\n" + _SCRIPT.read_text(encoding="utf-8")
            process = self.transport(
                ["aside", "repl", "--json", script], capture_output=True, encoding="utf-8",
                timeout=12, check=False,
            )
            if process.returncode or not isinstance(process.stdout, str) or len(process.stdout) > _MAX_RECEIPT_SIZE:
                return None
            receipt = _receipt(process.stdout)
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, RecursionError):
            return None
        return receipt if receipt and receipt.get("op") == request["op"] else None

    def _navigate(self, command):
        url = _HOME_URL
        if command.action == Action.SEARCH:
            url += "results?" + urlencode({"search_query": command.value})
        receipt = self._request({"op": command.action.value, "url": url})
        parsed = _youtube_url(receipt.get("url")) if receipt and receipt.get("ok") is True else None
        if parsed and command.action == Action.OPEN and parsed.path == "/":
            return "유튜브를 열었어요."
        if parsed and command.action == Action.SEARCH and parsed.path == "/results":
            if parse_qs(parsed.query).get("search_query") == [command.value]:
                return "유튜브에 검색 결과를 열었어요."
        return _UNVERIFIED

    def _videos(self):
        receipt = self._request({"op": "list"})
        if receipt and receipt.get("error") == "cleanup":
            return None, _LIST_STOPPED
        if not receipt or receipt.get("ok") is not True or not isinstance(receipt.get("videos"), list):
            return None, _UNVERIFIED
        videos = [video for video in receipt["videos"] if _identity(video)]
        if len(videos) > _MAX_OPTIONS or len({video["targetId"] for video in videos}) != len(videos):
            return None, _UNVERIFIED
        return videos, None

    def _apply(self, command, video):
        action = command.action
        target = _identity(video)
        request = {"op": action.value, "target": target}
        if command.value is not None:
            request["value"] = command.value
        receipt = self._request(request)
        notice = f" {_CLEANUP_FAILED}" if receipt and receipt.get("cleanup") is False else ""
        if not receipt or receipt.get("ok") is not True:
            reply = _PLAYER_UNAVAILABLE if receipt and receipt.get("error") == "unloaded" else _UNVERIFIED
            return reply + notice
        before, after = receipt.get("before"), receipt.get("after")
        if _identity(before) != target or _identity(after) != target:
            return _UNVERIFIED + notice
        if not _player_state(before) or not _player_state(after):
            return _PLAYER_UNAVAILABLE + notice
        return _describe(command, before, after) + notice

    def _follow_up(self, text, state):
        pending = _pending(state)
        if pending is None:
            return None
        command, choices, page = pending
        selection = _selection_request(text, choices)
        if selection is None:
            return None
        if isinstance(selection, str):
            last_page = (len(choices) - 1) // _PAGE_SIZE
            page = max(0, min(last_page, page + _PAGE_MOVES[selection]))
            state["pending"]["page"] = page
            _write_json(self.state_path, state)
            return _prompt(choices, page)
        indices, override = selection
        if override is not None:
            # The new action supersedes the spoken prompt even if its tab cannot be used.
            state.pop("pending")
            _write_json(self.state_path, state)
            if override.action == Action.REJECT:
                return _REJECTED
            if override.action == Action.INVALID:
                return str(override.value)
            if len(indices) != 1:
                return _TAB_NOT_CONFIRMED
            command = override
        if len(indices) != 1:
            return _prompt(choices, page)

        videos, failure = self._videos()
        if failure:
            return failure
        target = _identity(choices[indices[0]])
        state.pop("pending", None)
        video = next((video for video in videos if _identity(video) == target), None)
        if video is None:
            _write_json(self.state_path, state)
            return "선택한 탭이 닫혔거나 영상이 바뀌었어요. 유튜브 요청을 다시 말해 주세요."
        state["selected"] = target
        _write_json(self.state_path, state)
        return self._apply(command, video)

    def _handle_unprompted_tab(self, text, state):
        scoped = _SELECTION_SCOPE.sub("", _clean(text), count=1)
        if _PURE_ORDINAL_CHOICE.fullmatch(scoped):
            return str(_TAB_CHOICE_NEEDED.value)
        reference = _tab_reference(scoped)
        command = _tab_command(reference)
        if command is None:
            return str(_TAB_CHOICE_NEEDED.value)
        if command.action == Action.REJECT:
            return _REJECTED
        if not 1 <= reference.number <= _MAX_OPTIONS:
            return _TAB_NOT_CONFIRMED
        videos, failure = self._videos()
        if failure:
            return failure
        if not videos:
            return _NO_VIDEOS
        if reference.number > len(videos):
            return _TAB_NOT_CONFIRMED
        if len(videos) > 1:
            return self._offer_videos(command, videos, state)
        if not _player_state(videos[0]):
            return _PLAYER_UNAVAILABLE
        return self._apply(command, videos[0])

    def _handle_player(self, command, state):
        videos, failure = self._videos()
        if failure:
            return failure
        if not videos:
            return _NO_VIDEOS
        selected = _identity(state.get("selected"))
        video = next((video for video in videos if selected and _identity(video) == selected), None)
        if video or len(videos) == 1:
            return self._apply(command, video or videos[0])
        playing = [video for video in videos if video.get("paused") is False and _player_state(video)]
        if len(playing) == 1 and all(_player_state(video) for video in videos):
            return self._apply(command, playing[0])
        return self._offer_videos(command, videos, state)

    def _offer_videos(self, command, videos, state):
        choices = [{**_identity(video), "title": _title(video)} for video in videos]
        state["pending"] = {
            "expires": time.time() + _SELECTION_TTL,
            "command": {"action": command.action.value, "value": command.value},
            "choices": choices,
        }
        _write_json(self.state_path, state)
        return _prompt(choices)

    def _handle_locked(self, text, command, state):
        # An ordinal tab choice needs the live prompt rather than the stateless reply.
        if command is None or command in (_UNSUPPORTED_YOUTUBE, _TAB_CHOICE_NEEDED):
            reply = self._follow_up(text, state)
            if reply is not None or command is None:
                return reply
        if "pending" in state:
            state.pop("pending")
            _write_json(self.state_path, state)
        if command == _TAB_CHOICE_NEEDED:
            return self._handle_unprompted_tab(text, state)
        if command.action == Action.REJECT:
            return _REJECTED
        if command.action == Action.INVALID:
            return str(command.value)
        if command.action in {Action.OPEN, Action.SEARCH}:
            return self._navigate(command)
        return self._handle_player(command, state)

    def handle(self, text: str) -> str | None:
        command = parse_command(text)
        if command is None and not self.recognizes(text):
            return None
        try:
            self.state_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            fd = os.open(
                self.state_path.with_suffix(".lock"),
                os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
            )
            with os.fdopen(fd, "w") as lock:
                info = os.fstat(lock.fileno())
                if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                    return _UNVERIFIED
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                reply = self._handle_locked(text, command, _read_json(self.state_path))
                return reply or "유튜브 탭 선택 시간이 지났어요. 유튜브 요청을 다시 말해 주세요."
        except BlockingIOError:
            return "앞선 유튜브 요청을 처리 중이에요."
        except OSError:
            return _UNVERIFIED


def _prompt(choices, page=0):
    start = page * _PAGE_SIZE
    end = start + _PAGE_SIZE
    listings = ". ".join(
        f"{index}번, {_title(video)[:55]}" for index, video in enumerate(choices[start:end], start + 1)
    )
    reply = f"유튜브 영상 탭이 {len(choices)}개 있어요. {listings}. 다시 불러서 번호나 제목을 말해 주세요."
    pages = []
    if start > 0:
        pages.append("이전 목록")
    if end < len(choices):
        pages.append("다음 목록")
    if pages:
        reply += f" {'이나 '.join(pages)}도 요청할 수 있어요."
    return reply


def _describe(command, before, after):
    action = command.action
    if action == Action.STATUS:
        playback = "일시 정지 상태예요" if after["paused"] else "재생 중이에요"
        return f"{_title(after)}, {playback}."
    replies = {
        Action.PAUSE: ("paused", True, "영상을 일시 정지했어요."),
        Action.PLAY: ("paused", False, "영상을 재생했어요."),
        Action.MUTE: ("muted", True, "영상의 소리를 껐어요."),
        Action.UNMUTE: ("muted", False, "영상의 소리를 켰어요."),
    }
    if action in replies:
        key, expected, message = replies[action]
        return message if after[key] is expected else _UNVERIFIED
    if action == Action.VOLUME:
        actual = round(after["volume"] * 100)
        return f"영상 볼륨을 {actual}퍼센트로 맞췄어요." if actual == command.value else _UNVERIFIED
    if action == Action.SEEK and before["duration"] is not None:
        expected = max(0, min(before["duration"], before["currentTime"] + command.value))
        if abs(after["currentTime"] - expected) > 1:
            return _UNVERIFIED
        if expected == 0:
            return "영상 처음으로 이동했어요."
        if expected == before["duration"]:
            return "영상 끝으로 이동했어요."
        seconds = round(after["currentTime"] - before["currentTime"])
        if abs(seconds) > 0 and (seconds > 0) == (command.value > 0):
            direction = "앞으로" if seconds > 0 else "뒤로"
            return f"{abs(seconds)}초 {direction} 이동했어요."
    return _UNVERIFIED


def recognizes(text: str) -> bool:
    return AsideMedia().recognizes(text)


def handle(text: str) -> str | None:
    return AsideMedia().handle(text)
