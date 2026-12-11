"""Deterministic, I/O-free model routing policy (ADR-0004 п. 1)."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

RouteTier = Literal['fast', 'balanced', 'pro']
POLICY_VERSION = 'v1'
TIER_ORDER: dict[RouteTier, int] = {'fast': 0, 'balanced': 1, 'pro': 2}
MAX_SIMPLE_MESSAGE_CHARS = 600
MAX_SIMPLE_CONTEXT_CHARS = 2_500

_CODE_RE = re.compile(
    r'```|`[^`\n]+`|\b(def|class|import|function|const|SELECT|INSERT|UPDATE)\s|[{};][ \t]*$'
    r'|Traceback|\b[A-Za-z_]\w*(?:Error|Exception)\b|File "[^"\n]+", line \d+'
    r'|\b\w+[ \t]*=[ \t]*[\w.]+\(|\bprint\(|\bconsole\.log\(|\bpanic:\s|=>|->'
    r'|\b(?:python|javascript|typescript|rust|golang|java|kotlin|swift|sql|postgres\w*|redis'
    r'|docker|kubernetes|fastapi|react|nextjs|async|await|threads?|mutex|cache|lru|regex|api)\b'
    r'|c\+\+|кэш|потокобезопасн|thread-safe'
    r'|\^|\bsqrt\b|[=<>]{1,2}\s*-?\d|\b[xyz]\s*[+\-*/^=]',
    re.IGNORECASE | re.MULTILINE,
)
# "go" is a common English verb: match the language only in a technical context (case-sensitive).
_GO_RE = re.compile(r'\b(?:on|in|на)[ \t]+Go\b|\bGo[ \t]+(?:code|func|struct|routine)')
_COMPLEX_RE = re.compile(
    r'архитектур|спроектируй|сравни|проанализируй|оптимизируй|алгоритм|миграци|транзакци'
    r'|конкурентн|дефект|design|architecture|trade-off|benchmark|формул|уравнени|интеграл'
    r'|докаж|реализуй|напиши[ \t]+(?:\S+[ \t]+)?(?:код|функци|класс|скрипт|запрос|тест|сервис'
    r'|алгоритм|сортировк|программ)|разработай|исправь[ \t]+баг|отладь|\bimplement'
    r'|\bwrite[ \t]+(?:a[ \t]+)?(?:function|class|script|query|code|service|test|thread-safe)'
    r'|\brefactor|\boptimi[sz]e|\bdebug|\banaly[sz]e|\bcompare|\barchitect'
    r'|^[ \t]*\d+[.)][ \t]+\S[^\n]*\n[ \t]*\d+[.)][ \t]+\S',
    re.IGNORECASE | re.MULTILINE,
)
# Analytical/engineering/maths task markers; split out to keep each regex scan fast.
_TASK_RE = re.compile(
    r'составь|распиши|реши|объясни|обоснуй|оцени|разбери|план(?!ет)|стратеги|риск|монолит'
    r'|микросервис|кэш|рюкзак|договор|юридическ|b2b|saas|\bprove\b|\bplan\b|\bbuild\b'
    r'|\bexplain\b|\bsolve\b|\bstrategy\b|\brisks?\b|\bmicroservices?\b|\bmonolith\b'
    r'|\birrational\b|\brigorous',
    re.IGNORECASE,
)
_REFERENCE_RE = re.compile(
    r'не работает|ошибк|поправь|исправь|пункт|предыдущ|выше|ещё раз|еще раз|подробнее'
    r'|почему так|не так|переделай|doesn\'t work|does not work|not working'
    r'|\bfix[ \t]+(?:it|item|point|step|that|this)\b|\bprevious|\babove\b|try again|\brewrite'
    r'|\bredo\b|\belaborate|why did',
    re.IGNORECASE,
)
# The whole message must be pleasantries: a greeting followed by a real task is not simple.
_GREETING_RE = re.compile(
    r'^\W*(?:привет|здравствуй(?:те)?|добрый[ \t]+(?:день|вечер)|доброе[ \t]+утро|спасибо'
    r'|благодарю|кто[ \t]+ты|что[ \t]+ты[ \t]+умеешь|hello|hi|hey|thanks|thank[ \t]+you'
    r'|who[ \t]+are[ \t]+you)\b'
    r'(?:[\s,!?.]*(?:ассистент|бот|чат|друг|большое|как[ \t]+дела|что[ \t]+ты[ \t]+умеешь'
    r'|кто[ \t]+ты|how[ \t]+are[ \t]+you|so[ \t]+much|a[ \t]+lot)\b)?[\s,!?.)]*$'
    r'|^\W*пока[\s!?.]*$',
    re.IGNORECASE,
)
MAX_GREETING_CHARS = 60
_EDIT_RE = re.compile(
    r'^[ \t]*(?:переведи\b|исправь[ \t]+(?:опечатк|пунктуаци)|перефразируй\b|translate\b'
    r'|fix[ \t]+typos\b|proofread\b|rephrase\b)',
    re.IGNORECASE,
)
# Closed one-command header before ':', newline or a quote: no commas, no conjunctions.
_EDIT_HEAD_RE = re.compile(
    r'^[ \t]*(?:переведи(?:[ \t]+текст|[ \t]+фразу)?(?:[ \t]+на[ \t]+[а-яёa-z-]+(?:[ \t]+язык)?)?'
    r'|исправь[ \t]+(?:опечатки|пунктуацию)(?:[ \t]+в[ \t]+тексте)?'
    r'|перефразируй(?:[ \t]+текст|[ \t]+фразу)?'
    r'|translate(?:[ \t]+(?:this|text|phrase))?(?:[ \t]+(?:to|into)[ \t]+[a-z]+)?'
    r'|fix[ \t]+typos(?:[ \t]+in)?|proofread(?:[ \t]+this)?|rephrase(?:[ \t]+this)?)[ \t]*$',
    re.IGNORECASE,
)
_NO_CONJ = r'(?!(?:и|или|а|and|or|then)\b)'
# Short unquoted translation: "Переведи на английский доброе утро" (1..5 plain words).
_EDIT_SHORT_RE = re.compile(
    r'^[ \t]*(?:переведи[ \t]+на[ \t]+[а-яё-]+|translate[ \t]+(?:to|into)[ \t]+[a-z]+)'
    rf'(?:[ \t]+{_NO_CONJ}[^\s,;:«»"]+){{1,5}}[ \t.?!]*$',
    re.IGNORECASE,
)
_QUOTE_TAIL_RE = re.compile(r'[ \t.?!]*$')
MAX_SHORT_EDIT_CHARS = 80
_CLOSE_QUOTE = {'«': '»', '"': '"'}
# Owner/project pronouns and engineering vocabulary disqualify a "fact" question.
_NOT_FACT_RE = re.compile(
    r'\b(?:мо[йеёияю]\w*|наш\w*|тво[йеёияю]\w*|ваш\w*|my|our|your)\b'
    r'|сервис|прод|приложени|разработк|утечк|памят|стоить|стоимост|контракт|слаб\w+[ \t]+мест'
    r'|найди|оцени|bottleneck|service|memory|leak|\bways\b|board|\btile|likely'
    r'|\b(?:мне|нам|тебе|вам|лучше|стоит|купить|should[ \t]+i|better)\b',
    re.IGNORECASE,
)
# Whole-message closed forms only (anchored ^...$); open prefixes stay balanced.
_W = r'[«"]?[\w-]+[»"]?'
# Authorship object: a quoted title or 1..3 words, never a deictic/personal pronoun.
_NO_DEIXIS = (
    r'(?!(?:этот|эта|эту|это|эти|тот|ту|меня|тебя|него|неё|нее|нас|вас|нам|мне'
    r'|this|that|these|those|me|us|him|her|instead)\b)'
)
_WORK = (
    rf'(?:«[^»\n]{{1,40}}»|"[^"\n]{{1,40}}"|{_NO_DEIXIS}[\w-]+(?:[ \t]+{_NO_DEIXIS}[\w-]+){{0,2}})'
)
_QUESTION_RE = re.compile(
    r'^[ \t]*(?:'
    rf'(?:какая[ \t]+)?столица[ \t]+{_W}(?:[ \t]+{_W}){{0,2}}'
    rf'|кто[ \t]+(?:написал|автор|создал|открыл|изобр[её]л)[ \t]+{_WORK}'
    r'|в[ \t]+каком[ \t]+году[ \t]+(?:родился|родилась|умер|умерла|основан[аоы]?|открыт[аоы]?'
    r'|изобрет[её]н[аоы]?|вышел|вышла|началась|закончилась|произош(?:[её]л|ла|ло))'
    rf'(?:[ \t]+{_W}){{1,4}}'
    rf'|что[ \t]+означает[ \t]+слово[ \t]+[«"]?{_W}(?:[ \t]+{_W})?[»"]?'
    r'|сколько[ \t]+будет[ \t]+-?\d+(?:[.,]\d+)?[ \t]*[-+*/×xх:][ \t]*-?\d+(?:[.,]\d+)?'
    r'|сколько[ \t]+(?:дней|часов|минут|секунд|планет|метров|сантиметров|километров|граммов)'
    rf'[ \t]+в[ \t]+{_W}(?:[ \t]+{_W}){{0,3}}'
    rf'|what[ \t]+is[ \t]+the[ \t]+capital[ \t]+of[ \t]+{_W}(?:[ \t]+{_W}){{0,2}}'
    rf'|who[ \t]+(?:wrote|invented|discovered)[ \t]+{_WORK}'
    r'|how[ \t]+many[ \t]+(?:planets|days|hours|minutes|seconds|meters|centimeters|kilometers)'
    rf'(?:[ \t]+(?:are|is|in|there))*(?:[ \t]+{_W}){{1,5}}'
    r')[ \t]*[?.!]*[ \t]*$',
    re.IGNORECASE,
)
MAX_FACT_QUESTION_CHARS = 80


@dataclass(frozen=True)
class RouteDecision:
    decided_tier: RouteTier
    reasons: tuple[str, ...]
    policy_version: str = POLICY_VERSION


def max_tier(*tiers: RouteTier | None) -> RouteTier:
    return max((t for t in tiers if t is not None), key=TIER_ORDER.__getitem__, default='fast')


def _is_code(text: str) -> bool:
    return bool(_CODE_RE.search(text) or _GO_RE.search(text))


def _complexity_reasons(messages: Sequence[dict[str, str]]) -> tuple[str, ...]:
    if any(m['role'] == 'system' for m in messages):
        return ('digest_present',)
    users = [m['content'] for m in messages if m['role'] == 'user']
    reasons: list[str] = []
    if any(len(text) > MAX_SIMPLE_MESSAGE_CHARS for text in users):
        reasons.append('long_message')
    if sum(len(m['content']) for m in messages) > MAX_SIMPLE_CONTEXT_CHARS:
        reasons.append('long_context')
    if reasons:
        # Already balanced: skip regex scans so huge inputs cost O(1) passes (ADR-0004 п. 1).
        return tuple(reasons)
    if any(_is_code(m['content']) for m in messages if m['role'] != 'system'):
        reasons.append('code_detected')
    if any(_COMPLEX_RE.search(text) or _TASK_RE.search(text) for text in users):
        reasons.append('complex_marker')
    if len(users) > 1 and _REFERENCE_RE.search(users[-1]):
        reasons.append('context_reference')
    return tuple(reasons)


def _is_simple_edit(text: str) -> bool:
    """Closed grammar: one command header + delimited text, or a short unquoted translation."""
    cut = min((i for i in (text.find(c) for c in ':«"\n') if i >= 0), default=-1)
    if cut < 0:
        return len(text) <= MAX_SHORT_EDIT_CHARS and bool(_EDIT_SHORT_RE.search(text))
    if not _EDIT_HEAD_RE.search(text[:cut]):
        return False
    rest = text[cut:] if text[cut] in _CLOSE_QUOTE else text[cut + 1 :].lstrip()
    if not rest or rest[0] not in _CLOSE_QUOTE:
        return text[cut] != '"' and text[cut] != '«'
    end = rest.find(_CLOSE_QUOTE[rest[0]], 1)
    return end > 0 and bool(_QUOTE_TAIL_RE.match(rest[end + 1 :]))


def _simple_class(text: str) -> str | None:
    """Positive match against a self-contained simple request class (ADR-0004 п. 1)."""
    stripped = text.strip()
    if len(stripped) <= MAX_GREETING_CHARS and _GREETING_RE.search(stripped):
        return 'greeting'
    if len(stripped) > MAX_SIMPLE_MESSAGE_CHARS:
        return None
    if _EDIT_RE.search(stripped) and _is_simple_edit(stripped):
        return 'translation_or_edit'
    if (
        len(stripped) <= MAX_FACT_QUESTION_CHARS
        and not _NOT_FACT_RE.search(stripped)
        and _QUESTION_RE.search(stripped)
    ):
        return 'short_fact_question'
    return None


def _simple_reason(messages: Sequence[dict[str, str]]) -> str | None:
    """Every user turn in the window must be simple; the reason comes from the last one."""
    classes = [_simple_class(m['content']) for m in messages if m['role'] == 'user']
    if not classes or None in classes:
        return None
    return classes[-1]


def decide_route(
    messages: Sequence[dict[str, str]], *, floor: RouteTier | None = None
) -> RouteDecision:
    """Balanced is the safe default; fast needs no complexity AND a positive simple match.

    The auto path never picks pro: a pro floor is clamped to balanced.
    """
    auto_floor: RouteTier | None = 'balanced' if floor == 'pro' else floor
    reasons = _complexity_reasons(messages)
    auto: RouteTier = 'balanced'
    if not reasons:
        simple = _simple_reason(messages)
        if simple is None:
            reasons = ('unclassified_default_balanced',)
        else:
            auto, reasons = 'fast', (simple,)
    tier = max_tier(auto, auto_floor)
    if auto_floor is not None and TIER_ORDER[auto_floor] > TIER_ORDER[auto]:
        reasons = (*reasons, f'floor_{auto_floor}')
    return RouteDecision(decided_tier=tier, reasons=reasons)
