import re
from datetime import date
from functools import lru_cache

from snowballstemmer import stemmer

WORD = re.compile(r"[^\W_]+")
_RUSSIAN = re.compile(r"[а-яё]+")
_STOP_WORDS = set("""
    a an and are as at be by can do does for from how i in is it of on or please tell that the
    there this to was were what when where which who why will with would you
    в во для за и из или как когда к на над о об от по под при про с со у что где кто
    какой какая какое какие какому чем почему сколько был была были будет будут это ли мне
    он она оно они его её ее их нём нем ней них
    расскажи скажи подскажи можно узнать пожалуйста запланирован запланирована запланировано
""".split())
_EVENT = r"(?:спектакл\w*|концерт\w*|мероприяти\w*|представлени\w*|показ\w*|performance\w*|concert\w*|event\w*|show\w*)"
_DATE_QUESTION = re.compile(r"\b(?:когда|дат\w*|какого числа|на какое число|when|date|what day)\b")
_TIME_QUESTION = re.compile(r"\b(?:во сколько|в котор\w+ час|в какое время|время начала|what time|start time)\b")
_OTHER_INTENT = re.compile(r"\b(?:куп\w*|покуп\w*|приобрет\w*|возврат\w*|заканчива\w*|законч\w*|длится|продолжительност\w*|purchas\w*|refund\w*|end|ends|duration)\b")
EVENT_START = re.compile(
    rf"\b(?:начал[оа]|начина[ею]тся|начн[её]тся|состоится|пройд[её]т|starts?|begins?|takes place)\b"
    rf"|\b(?:дат[аы]\s+{_EVENT}|{_EVENT}(?:\s+date)?)\s*[:—–]", re.IGNORECASE,
)
DATE_NOISE = re.compile(r"\b(?:покуп\w*|приобрет\w*|возврат\w*|выдач\w*|выдан\w*|закон\w*|оплач\w*|purchas\w*|refund\w*|issued|invoice)\b", re.IGNORECASE)
UNCONFIRMED = re.compile(
    r"\b(?:не|нет|может|возможно|предварительн\w*|ориентировочн\w*|отмен\w*|перенес\w*|"
    r"not|might|tentative\w*|cancel\w*|postpon\w*)\b", re.IGNORECASE,
)
_MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
_DATE = re.compile(rf"(?<!\d)(?:(\d{{4}})-(\d{{2}})-(\d{{2}})|(\d{{1,2}})([./])(\d{{1,2}})\5(\d{{4}}|\d{{2}})|(\d{{1,2}})\s+({'|'.join(_MONTHS)})\s+(\d{{4}}))(?!\d)", re.IGNORECASE)
_TIME = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])")
_SIGNED_NUMBER = r"[+−-]?\d+(?:[.,]\d+)?"
_PERCENT = r"[ \t\u00a0\u202f]*(?:%|процент(?:а|ов)?\b|percent\b)"
_NUMBER = re.compile(rf"({_SIGNED_NUMBER})({_PERCENT})?", re.IGNORECASE)
_NUMBER_RANGE = re.compile(
    rf"({_SIGNED_NUMBER})({_PERCENT})?[ \t]*(?:[-–—]|(?:до|to)\b)[ \t]*({_SIGNED_NUMBER})({_PERCENT})?",
    re.IGNORECASE,
)
_EVENT_QUALIFIERS = re.compile(rf"\b(?:{_EVENT}|дат\w*|числ\w*|начал\w*|начина\w*|начн\w*|состо\w*|пройд\w*|врем\w*|сколько|day|time|start\w*|begin\w*|take\w*|place)\b")


def words(value: str) -> list[str]:
    return WORD.findall(value.casefold())


@lru_cache(maxsize=4096)
def word_stem(word: str) -> str:
    if len(word) >= 4 and _RUSSIAN.fullmatch(word):
        return stemmer("russian").stemWord(word.replace("ё", "е"))
    return word


def keywords(query: str) -> list[str]:
    return list(dict.fromkeys(word for word in words(query) if word not in _STOP_WORDS))[:24]


def event_question(query: str) -> tuple[str | None, set[str]]:
    query = query.casefold()
    if not re.search(rf"\b{_EVENT}\b", query) or _OTHER_INTENT.search(query):
        return None, set()
    if _TIME_QUESTION.search(query):
        intent = "time"
    elif _DATE_QUESTION.search(query):
        intent = "date"
    else:
        return None, set()
    subject = _EVENT_QUALIFIERS.sub(" ", query)
    return intent, {word_stem(word) for word in keywords(subject) if word not in {"число", "числа"}}


def event_terms(value: str) -> set[str]:
    return {word_stem(match.group()) for match in re.finditer(rf"\b{_EVENT}\b", value.casefold())}


def dates(value: str) -> set[date]:
    found = set()
    for match in _DATE.finditer(value):
        year, month, day, numeric_day, _, numeric_month, numeric_year, word_day, word_month, word_year = match.groups()
        if numeric_year:
            year, month, day = numeric_year, numeric_month, numeric_day
            if len(year) == 2:
                year = f"20{year}"
        elif word_year:
            year, month, day = word_year, str(_MONTHS.index(word_month.casefold()) + 1), word_day
        try:
            found.add(date(int(year), int(month), int(day)))
        except ValueError:
            continue
    return found


def times(value: str) -> set[str]:
    return {f"{int(hour):02}:{minute}" for hour, minute in _TIME.findall(value)}


def numeric_facts(value: str) -> set[date | str]:
    remainder = _TIME.sub(" ", _DATE.sub(" ", value))

    def unpack_range(match: re.Match[str]) -> str:
        start, start_unit, end, end_unit = match.groups()
        unit = "%" if start_unit or end_unit else ""
        return f" {start}{unit} {end}{unit} "

    expanded = _NUMBER_RANGE.sub(unpack_range, remainder)
    numbers = {number.replace(",", ".").replace("−", "-") + ("%" if unit else "")
               for number, unit in _NUMBER.findall(expanded)}
    return dates(value) | times(value) | numbers


def format_calendar_date(day: date, question: str) -> str:
    if _RUSSIAN.search(question.casefold()):
        return f"{day.day} {_MONTHS[day.month - 1]} {day.year} года"
    return day.isoformat()
