import time

import pytest

from services import routing
from services.routing import POLICY_VERSION, _simple_class, decide_route


def _u(*texts: str) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = []
    for text in texts:
        if messages:
            messages.append({'role': 'assistant', 'content': 'ok'})
        messages.append({'role': 'user', 'content': text})
    return messages


@pytest.mark.parametrize(
    'texts',
    [
        ('Привет!',),
        ('Какая столица Франции?',),
        ('Переведи на английский: доброе утро',),
        ('Привет', 'Спасибо!'),
        ('Hello!',),
        ('Исправь опечатки в тексте: превет как дила',),
        ('Translate to English: good morning',),
        ('What is the capital of France?',),
        ('How many planets are in the Solar System?',),
        ('Привет',),
        ('Переведи на английский: «Сервер временно недоступен»',),
        ('Исправь опечатки: превет, как дила?',),
        ('Сколько планет в Солнечной системе?',),
        ('Сколько будет 17 + 25?',),
        ('Сколько будет 17 * 23',),
        ('Кто написал «Войну и мир»?',),
        ('Переведи: кошка и собака',),
        ('Переведи на английский доброе утро',),
        ('Кто открыл пенициллин?',),
        ('Who wrote Hamlet?',),
        ('В каком году родился Пушкин?',),
    ],
)
def test_simple_requests_go_fast(texts: tuple[str, ...]) -> None:
    decision = decide_route(_u(*texts))
    assert decision.decided_tier == 'fast'
    assert decision.reasons[0] in ('greeting', 'translation_or_edit', 'short_fact_question')
    assert decision.policy_version == POLICY_VERSION


@pytest.mark.parametrize(
    ('texts', 'reason'),
    [
        (('```python\nprint(1)\n```',), 'code_detected'),
        (('def foo(x): return x',), 'code_detected'),
        (('Traceback (most recent call last):\n  File "a.py", line 3',), 'code_detected'),
        (('Спроектируй архитектуру сервиса',), 'complex_marker'),
        (('Сравни trade-off двух подходов',), 'complex_marker'),
        (('1. сделай вход\n2. сделай выход\n3. сделай тесты',), 'complex_marker'),
        (('а' * 601,), 'long_message'),
        (('```js\nconst a = 1\n```', 'не работает, поправь пункт 2'), 'code_detected'),
        (('Привет', 'не работает, поправь пункт 2'), 'context_reference'),
        (('Реализуй потокобезопасный LRU-кэш на Go',), 'code_detected'),
        (('Write a thread-safe LRU cache in Rust with TTL eviction',), 'complex_marker'),
        (('Напиши быструю сортировку на Python',), 'complex_marker'),
        (('x = foo(1)\nprint(x)\nпочему None?',), 'code_detected'),
        (('panic: runtime error: index out of range',), 'code_detected'),
        (("Hi -> doesn't work, fix item 2",), 'code_detected'),
        (('Hi', "doesn't work, fix item 2"), 'context_reference'),
        (('Write it in Go code please',), 'code_detected'),
    ],
)
def test_complex_requests_go_balanced(texts: tuple[str, ...], reason: str) -> None:
    decision = decide_route(_u(*texts))
    assert decision.decided_tier == 'balanced'
    assert reason in decision.reasons


def test_unclassified_statement_defaults_to_balanced() -> None:
    decision = decide_route(_u('Мне нужно подготовить отчёт для руководства к пятнице'))
    assert decision.decided_tier == 'balanced'
    assert decision.reasons == ('unclassified_default_balanced',)


def test_simple_last_message_after_non_simple_turn_stays_balanced() -> None:
    decision = decide_route(_u('Мне нужен план переезда', 'Спасибо!'))
    assert decision.decided_tier == 'balanced'


def test_long_context_and_digest_go_balanced() -> None:
    assert decide_route(_u(*['слово ' * 90] * 6)).reasons == ('long_context',)
    simple = _u('Привет', 'Спасибо')
    assert decide_route(simple).decided_tier == 'fast'
    with_digest = decide_route(simple, has_digest=True)
    assert with_digest.decided_tier == 'balanced'
    assert with_digest.reasons == ('digest_present',)


def test_floor_is_monotonic_and_auto_never_pro() -> None:
    assert decide_route(_u('Привет'), floor='balanced').decided_tier == 'balanced'
    assert decide_route(_u('Спроектируй архитектуру')).decided_tier == 'balanced'
    clamped = decide_route(_u('Привет'), floor='pro')
    assert clamped.decided_tier == 'balanced'
    assert clamped.reasons == ('greeting', 'floor_balanced')


def test_two_numbered_items_without_trailing_newline_go_balanced() -> None:
    decision = decide_route(_u('1. сделай вход\n2. сделай выход'))
    assert decision.decided_tier == 'balanced'
    assert 'complex_marker' in decision.reasons


def test_code_in_assistant_reply_keeps_follow_up_balanced() -> None:
    messages = [
        {'role': 'user', 'content': 'Напиши быструю сортировку на Python'},
        {'role': 'assistant', 'content': '```python\ndef qsort(a):\n    return a\n```'},
        {'role': 'user', 'content': 'а теперь сделай её устойчивой для пустого списка'},
    ]
    decision = decide_route(messages)
    assert decision.decided_tier == 'balanced'
    assert 'code_detected' in decision.reasons


@pytest.mark.parametrize(
    'text',
    [
        'a' * 20_000,
        '\n' * 20_000,
        '1. a\n' * 4_000,
        ';' + ' ' * 20_000,
        'x' + ' ' * 20_000 + '=',
        'напиши ' * 2_900,
        'привет ' * 2_900,
        'a=' * 10_000,
        'Go ' * 6_700,
        'fix ' * 5_000,
    ],
)
def test_pathological_input_is_classified_fast(text: str) -> None:
    started = time.perf_counter()
    decide_route([{'role': 'user', 'content': text}])
    _simple_class(text)
    assert time.perf_counter() - started < 0.01


@pytest.mark.parametrize(
    'pattern',
    [
        '_CODE_RE',
        '_GO_RE',
        '_COMPLEX_RE',
        '_TASK_RE',
        '_REFERENCE_RE',
        '_GREETING_RE',
        '_EDIT_RE',
        '_QUESTION_RE',
        '_EDIT_HEAD_RE',
        '_EDIT_SHORT_RE',
        '_NOT_FACT_RE',
    ],
)
@pytest.mark.parametrize('text', ['напиши ' * 2_900, 'a=' * 10_000, 'Go ' * 6_700, 'a' * 20_000])
def test_each_regex_is_linear_on_20k_chars(pattern: str, text: str) -> None:
    compiled = getattr(routing, pattern)
    started = time.perf_counter()
    compiled.search(text)
    assert time.perf_counter() - started < 0.050


@pytest.mark.parametrize(
    'text',
    [
        'Привет! Составь мне стратегию выхода B2B SaaS на рынок ФРГ',
        'Спасибо, теперь распиши подробный план обучения на 12 недель',
        'Пока не понимаю, как решить задачу о рюкзаке',
        'Hi, prove that sqrt(2) is irrational, rigorously',
        'Какие риски у перехода с монолита на микросервисы для команды из 5 человек?',
        'Реши: x^2 - 5x + 6 = 0?',
        'Переведи на английский и объясни юридические риски этого пункта договора',
        'Где находится утечка памяти в моём сервисе',
        'Когда начал падать наш прод и что с этим делать',
        'Сколько будет стоить разработка мобильного приложения для доставки еды',
        'How many ways are there to tile a 2xn board with dominoes',
        'Where is the bottleneck in my service likely to be',
        'Переведи на английский мой контракт с подрядчиком и найди в нём слабые места',
        'Translate this paragraph into German and explain the idioms in it',
        'Переведи письмо партнёру и проверь, не звучит ли оно грубо',
        'Переведи на английский и составь ответ: «Спасибо за предложение»',
        'Какая столица лучше для переезда моей семьи?',
        'Сколько дней в среднем занимает разработка MVP?',
        'Почему падает наш сервис по ночам',
        'Переведи: «привет», а потом напиши сочинение на 500 слов',
        'В каком году мне лучше купить квартиру',
        'Переведи письмо клиента и ответь на него от имени компании',
        'Переведи «привет» и ответь на вопрос, в чём смысл жизни',
        'Переведи мне этот текст и расскажи, о чём он',
        'Переведи и расскажи, что тут не так: «Сервер временно недоступен»',
        'Translate the following contract clause and tell me whether it is enforceable',
        'Proofread and tell me if the reasoning holds',
        'Rephrase this so that it persuades the investor, and tell me which version is stronger',
        'В каком году выгоднее брать ипотеку',
        'Кто написал этот отчёт вместо меня',
    ],
)
def test_review_regressions_go_balanced(text: str) -> None:
    assert decide_route(_u(text)).decided_tier == 'balanced'
