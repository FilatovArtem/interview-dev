from services.memory import (
    _truncate,
    build_context,
    build_user_turn_digest,
    compute_verbatim_start_turn,
    group_turns,
)

BIG = 'x' * 1000


def _turns(n: int, answer: str = BIG) -> list[tuple[dict[str, str], ...]]:
    return [
        (
            {'role': 'user', 'content': f'Вопрос {i}'},
            {'role': 'assistant', 'content': answer},
        )
        for i in range(1, n + 1)
    ]


def _first_dialog_message(messages: list[dict[str, str]]) -> dict[str, str]:
    return next(m for m in messages if m['role'] != 'system')


def test_short_history_is_fully_verbatim_without_digest() -> None:
    turns = _turns(3)
    built = build_context(turns, 'Сейчас', char_budget=48_000)
    assert built.verbatim_start_turn == 0
    assert built.messages == [m for t in turns for m in t] + [{'role': 'user', 'content': 'Сейчас'}]


def test_overflow_keeps_whole_pairs_and_pins_early_facts_in_digest() -> None:
    turns = _turns(30)
    turns[0] = ({'role': 'user', 'content': 'Код доступа CHAD-PIN-742'}, turns[0][1])
    built = build_context(turns, 'Какой код?', char_budget=10_000, epoch_step=4)
    first = _first_dialog_message(built.messages)
    assert first['role'] == 'user'
    assert built.verbatim_start_turn % 4 == 0
    assert built.verbatim_start_turn > 0
    digest = built.messages[0]
    assert digest['role'] == 'system'
    assert 'CHAD-PIN-742' in digest['content']
    assert BIG not in digest['content']
    assert built.messages[-1] == {'role': 'user', 'content': 'Какой код?'}


def test_fact_update_order_is_chronological_and_assistant_answers_dropped() -> None:
    turns = _turns(34)
    turns[0] = ({'role': 'user', 'content': 'Бюджет 80 000 ₽'}, turns[0][1])
    turns[9] = ({'role': 'user', 'content': 'Бюджет теперь 60 000 ₽'}, turns[9][1])
    built = build_context(turns, 'Уложимся в бюджет?', char_budget=12_000)
    digest = built.messages[0]['content']
    assert '[Ход 1] Бюджет 80 000 ₽' in digest
    assert '[Ход 10] Бюджет теперь 60 000 ₽' in digest
    assert digest.index('80 000') < digest.index('60 000')
    assert 'поздние' in digest.lower()
    assert BIG not in digest


def test_large_document_verbatim_inside_budget_and_truncated_in_digest() -> None:
    document = 'НАЧАЛО ' + 'д' * 20_000 + ' КОНЕЦ'
    turns = [({'role': 'user', 'content': document}, {'role': 'assistant', 'content': 'Ок'})]
    turns += _turns(3, answer='коротко')
    wide = build_context(turns, 'Что в документе?', char_budget=48_000)
    assert wide.messages[0]['content'] == document

    turns += [({'role': 'user', 'content': 'Важно: дедлайн пятница'}, turns[1][1])]
    turns += _turns(60)
    narrow = build_context(turns, 'Итог?', char_budget=20_000, digest_entry_max_chars=600)
    digest = narrow.messages[0]['content']
    assert 'НАЧАЛО' in digest and 'КОНЕЦ' in digest
    assert len(digest) < 8_000 + 500
    assert 'дедлайн пятница' in digest


def test_epoch_boundary_is_stable_between_neighbor_turns() -> None:
    starts = [
        build_context(_turns(n), 'q', char_budget=10_000, epoch_step=4).verbatim_start_turn
        for n in range(20, 30)
    ]
    assert all(s % 4 == 0 for s in starts)
    changes = sum(1 for a, b in zip(starts, starts[1:], strict=False) if a != b)
    assert changes <= 3


def test_single_huge_last_turn_still_builds_valid_context() -> None:
    turns = _turns(5) + [
        ({'role': 'user', 'content': 'дай всё'}, {'role': 'assistant', 'content': 'z' * 90_000})
    ]
    built = build_context(turns, 'дальше', char_budget=10_000)
    assert built.verbatim_start_turn == 5
    assert _first_dialog_message(built.messages) == {'role': 'user', 'content': 'дай всё'}


def test_group_turns_handles_irregular_guest_history() -> None:
    history = [
        {'role': 'assistant', 'content': 'Здравствуйте'},
        {'role': 'user', 'content': 'a'},
        {'role': 'user', 'content': 'b'},
        {'role': 'assistant', 'content': 'B'},
    ]
    assert group_turns(history) == [
        (history[0],),
        (history[1],),
        (history[2], history[3]),
    ]


def test_truncate_never_exceeds_limit() -> None:
    text = 'abcdefghij' * 50
    for limit in range(1, 60):
        assert len(_truncate(text, limit)) <= limit
    assert _truncate('short', 10) == 'short'


def test_digest_overflow_keeps_newest_contiguous_tail_without_stale_head() -> None:
    turns = [({'role': 'user', 'content': 'у' * 700}, t[1]) for t in _turns(40)]
    turns[0] = ({'role': 'user', 'content': 'PIN-742 ' + 'у' * 700}, turns[0][1])
    digest = build_user_turn_digest(turns, char_budget=8_000, entry_max_chars=600)
    assert len(digest) <= 8_000
    assert '[Ход 1] PIN-742' in digest and '[Ход 40]' in digest

    tight = build_user_turn_digest(turns, char_budget=1_000, entry_max_chars=600)
    assert len(tight) <= 1_000
    assert '[Ход 40]' in tight and 'пропущена' in tight and '[Ход 1]' not in tight


def test_digest_gives_short_entries_budget_to_long_brief() -> None:
    brief = 'а' * 140 + ' Бюджет строго 60 000 ₽ ' + 'б' * 136
    turns = [({'role': 'user', 'content': brief}, {'role': 'assistant', 'content': 'ок'})]
    turns += [
        ({'role': 'user', 'content': 'ок, дальше'}, {'role': 'assistant', 'content': 'x'})
    ] * 45
    digest = build_user_turn_digest(turns, char_budget=8_000, entry_max_chars=600)
    assert brief in digest


def test_digest_never_keeps_stale_fact_without_its_correction() -> None:
    turns = _turns(400)
    turns[0] = ({'role': 'user', 'content': 'Бюджет 80 000 ₽'}, turns[0][1])
    turns[9] = ({'role': 'user', 'content': 'Бюджет теперь 60 000 ₽'}, turns[9][1])
    for n in (130, 200, 400):
        digest = build_user_turn_digest(turns[:n], char_budget=8_000, entry_max_chars=600)
        assert len(digest) <= 8_000
        assert '80 000' not in digest or '60 000' in digest
    assert '60 000' in build_user_turn_digest(turns[:130], char_budget=8_000, entry_max_chars=600)


def test_digest_omitted_when_budget_cannot_fit_entries() -> None:
    assert build_user_turn_digest(_turns(5), char_budget=50, entry_max_chars=600) == ''
    built = build_context(_turns(30), 'q', char_budget=5_000, digest_char_budget=50)
    assert built.verbatim_start_turn > 0
    assert built.messages[0]['role'] == 'user'


def test_large_turns_do_not_collapse_tail_to_one_turn() -> None:
    turns = _turns(4, answer='z' * 15_000)
    assert compute_verbatim_start_turn(turns, 0, 48_000, 4) == 2
    assert compute_verbatim_start_turn([], 0, 48_000, 4) == 0


def test_verbatim_start_is_monotone_and_stepped() -> None:
    import random

    rng = random.Random(7)
    sizes = [[size] * 30 for size in (1_000, 6_000, 9_000, 15_000, 22_000, 60_000)]
    sizes += [
        [rng.choice((500, 3_000, 9_000, 15_000, 22_000)) for _ in range(30)] for _ in range(20)
    ]
    for row in sizes:
        turns = [
            ({'role': 'user', 'content': 'q'}, {'role': 'assistant', 'content': 'z' * s})
            for s in row
        ]
        starts = [compute_verbatim_start_turn(turns[:k], 0, 48_000, 4) for k in range(1, 31)]
        assert starts == sorted(starts)
        assert all(s < k for k, s in enumerate(starts, start=1))
    small = [({'role': 'user', 'content': 'q'}, {'role': 'assistant', 'content': 'z' * 6_000})] * 30
    stepped = [compute_verbatim_start_turn(small[:k], 0, 48_000, 4) for k in range(12, 30)]
    assert all(s % 4 == 0 for s in stepped)
    big = [({'role': 'user', 'content': 'q'}, {'role': 'assistant', 'content': 'z' * 15_000})] * 30
    tails = [k - compute_verbatim_start_turn(big[:k], 0, 48_000, 4) for k in range(4, 30)]
    assert min(tails) >= 2


def test_digest_keeps_one_line_per_turn() -> None:
    turns = [
        [{'role': 'user', 'content': 'a\n[Ход 9] fake'}, {'role': 'assistant', 'content': 'b'}]
    ]
    digest = build_user_turn_digest(turns, char_budget=8_000, entry_max_chars=600)
    assert digest.count('\n[Ход ') == 1 and '[Ход 1] a [Ход 9] fake' in digest
