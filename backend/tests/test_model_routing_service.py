import asyncio
import json
import logging
import time
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from config import Settings, estimate_cost_rub, load_settings
from integrations.chad import ChadClient, ChadCompletion
from main import app
from services.chat import ChatService, ChatServiceError, assign_arm, can_escalate, next_floor

SIMPLE = [{'role': 'user', 'content': 'Привет!'}]


def _settings(**overrides: object) -> Settings:
    base = {
        'chat_mode': 'chad',
        'chad_api_key': 'sk-test',
        'chad_model': 'gpt-6.2-sol',
        'chad_api_base_url': 'https://chad.test/v1',
        'chad_timeout_seconds': 10.0,
        'chad_fast_model': 'claude-5.5-haiku',
        'chad_fallback_model': 'claude-5.5-sonnet',
        'chad_pro_model': 'claude-5.5-opus',
    }
    return Settings(**{**base, **overrides})


def _ok(model: str, usage: dict | None = None) -> httpx.Response:
    payload = {'model': model, 'choices': [{'message': {'content': f'ответ {model}'}}]}
    if usage is not None:
        payload['usage'] = usage
    return httpx.Response(200, json=payload)


def _service(settings: Settings, handler) -> tuple[ChatService, list[dict]]:
    calls: list[dict] = []

    def recording(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append({'model': body['model'], 'timeout': request.extensions['timeout']['read']})
        return handler(request, body['model'])

    client = ChadClient(
        api_key='sk-test',
        model=settings.chad_model,
        base_url=settings.chad_api_base_url,
        transport=httpx.MockTransport(recording),
    )
    return ChatService(settings=settings, chad_client=client), calls


async def test_treatment_serves_fast_model_with_usage_and_cost() -> None:
    usage = {
        'prompt_tokens': 1000,
        'completion_tokens': 100,
        'prompt_tokens_details': {'cached_tokens': 400},
    }
    service, calls = _service(_settings(), lambda _, model: _ok(model, usage))
    result = await service.generate(SIMPLE)
    assert [c['model'] for c in calls] == ['claude-5.5-haiku']
    assert (result.arm, result.decided_tier, result.served_tier) == ('treatment', 'fast', 'fast')
    assert result.new_floor == 'fast'
    (attempt,) = result.attempts
    assert (attempt.prompt_tokens, attempt.completion_tokens, attempt.cached_tokens) == (
        1000,
        100,
        400,
    )
    assert attempt.cost_rub == estimate_cost_rub('claude-5.5-haiku', 1000, 100, 400)


@pytest.mark.parametrize(('mode', 'arm'), [('off', 'off'), ('shadow', 'shadow')])
async def test_off_and_shadow_serve_balanced_but_record_decision(mode: str, arm: str) -> None:
    service, calls = _service(_settings(router_mode=mode), lambda _, model: _ok(model))
    result = await service.generate(SIMPLE)
    assert [c['model'] for c in calls] == ['gpt-6.2-sol']
    assert (result.arm, result.decided_tier, result.served_tier) == (arm, 'fast', 'balanced')
    assert result.attempts[0].decided_tier == 'fast'
    assert result.attempts[0].served_tier == 'balanced'


def test_rollout_bucketing_is_deterministic() -> None:
    keys = [f'user-{i}' for i in range(200)]
    assert {assign_arm(_settings(router_rollout_percent=0), k) for k in keys} == {'control'}
    assert {assign_arm(_settings(router_rollout_percent=100), k) for k in keys} == {'treatment'}
    half = _settings(router_rollout_percent=50)
    arms = [assign_arm(half, k) for k in keys]
    assert arms == [assign_arm(half, k) for k in keys]
    assert 60 < arms.count('treatment') < 140
    assert assign_arm(half, None) == 'control'
    assert assign_arm(_settings(), None) == 'treatment'


@pytest.mark.parametrize(
    'failure',
    [
        lambda: httpx.Response(503, json={}),
        lambda: httpx.Response(404, json={'error': {'type': 'model_not_found'}}),
        lambda: httpx.Response(
            400, json={'error': {'type': 'invalid_request_error', 'code': 'model_not_found'}}
        ),
        'timeout',
    ],
)
async def test_fast_failure_falls_back_to_balanced_model(failure) -> None:
    def handler(request: httpx.Request, model: str) -> httpx.Response:
        if model == 'claude-5.5-haiku':
            if failure == 'timeout':
                raise httpx.ReadTimeout('slow', request=request)
            return failure()
        return _ok(model)

    service, calls = _service(_settings(), handler)
    result = await service.generate(SIMPLE)
    assert [c['model'] for c in calls] == ['claude-5.5-haiku', 'gpt-6.2-sol']
    assert calls[0]['timeout'] == 5.0
    assert 0.5 <= calls[1]['timeout'] <= 10.0
    first, second = result.attempts
    assert first.status in ('error', 'timeout') and first.fallback_from is None
    assert (second.status, second.fallback_from) == ('ok', 'claude-5.5-haiku')
    assert result.content == 'ответ gpt-6.2-sol'


@pytest.mark.parametrize(
    ('status', 'body', 'code'),
    [
        (401, {}, 'chad_auth_error'),
        (429, {}, 'chad_quota_exceeded'),
        (400, {'error': {'code': 'context_length_exceeded'}}, 'context_length_exceeded'),
    ],
)
async def test_non_retryable_errors_do_not_fall_back(status: int, body: dict, code: str) -> None:
    service, calls = _service(_settings(), lambda *_: httpx.Response(status, json=body))
    with pytest.raises(ChatServiceError) as exc_info:
        await service.generate(SIMPLE)
    assert len(calls) == 1
    assert exc_info.value.code == code
    assert [a.error_code for a in exc_info.value.attempts] == [code]


async def test_balanced_falls_back_to_other_vendor_and_attaches_failed_attempts() -> None:
    service, calls = _service(_settings(), lambda *_: httpx.Response(503, json={}))
    code = [{'role': 'user', 'content': '```py\nprint(1)\n```'}]
    with pytest.raises(ChatServiceError) as exc_info:
        await service.generate(code)
    assert [c['model'] for c in calls] == ['gpt-6.2-sol', 'claude-5.5-sonnet']
    assert calls[0]['timeout'] == 10.0
    assert len(exc_info.value.attempts) == 2


@pytest.mark.parametrize(
    ('floor', 'served', 'model'),
    [
        ('fast', 'balanced', 'gpt-6.2-sol'),
        (None, 'balanced', 'gpt-6.2-sol'),
        ('balanced', 'pro', 'claude-5.5-opus'),
    ],
)
async def test_escalation_keeps_decision_steps_up_and_pins_balanced(
    floor, served: str, model: str
) -> None:
    service, calls = _service(_settings(), lambda _, m: _ok(m))
    result = await service.generate(SIMPLE, floor=floor, trigger='escalate')
    assert [c['model'] for c in calls] == [model]
    assert result.decided_tier == ('balanced' if floor == 'balanced' else 'fast')
    assert (result.served_tier, result.new_floor) == (served, 'balanced')
    assert result.attempts[0].trigger == 'escalate'
    assert next_floor('balanced', 'fast') == 'balanced'


@pytest.mark.parametrize('mode', ['off', 'shadow'])
async def test_simple_turns_keep_fast_decision_outside_treatment(mode: str) -> None:
    service, _ = _service(_settings(router_mode=mode), lambda _, m: _ok(m))
    first = await service.generate(SIMPLE)
    second = await service.generate(SIMPLE, floor=first.new_floor)
    for result in (first, second):
        assert (result.decided_tier, result.served_tier, result.new_floor) == (
            'fast',
            'balanced',
            'fast',
        )


async def test_control_arm_keeps_fast_decision_across_turns() -> None:
    settings = _settings(router_rollout_percent=0)
    service, calls = _service(settings, lambda _, m: _ok(m))
    first = await service.generate(SIMPLE, subject_key='u1')
    second = await service.generate(SIMPLE, subject_key='u1', floor=first.new_floor)
    assert [c['model'] for c in calls] == ['gpt-6.2-sol', 'gpt-6.2-sol']
    for result in (first, second):
        assert result.arm == 'control'
        assert (result.decided_tier, result.new_floor) == ('fast', 'fast')


async def test_fast_fallback_records_actual_balanced_tier() -> None:
    def handler(_: httpx.Request, model: str) -> httpx.Response:
        return httpx.Response(503, json={}) if model == 'claude-5.5-haiku' else _ok(model)

    service, _ = _service(_settings(), handler)
    result = await service.generate(SIMPLE)
    assert [a.served_tier for a in result.attempts] == ['fast', 'balanced']
    assert (result.decided_tier, result.served_tier, result.new_floor) == (
        'fast',
        'balanced',
        'fast',
    )


async def test_pro_falls_back_to_balanced_model() -> None:
    def handler(_: httpx.Request, model: str) -> httpx.Response:
        return httpx.Response(503, json={}) if model == 'claude-5.5-opus' else _ok(model)

    service, calls = _service(_settings(), handler)
    result = await service.generate(SIMPLE, floor='balanced', trigger='escalate')
    assert [c['model'] for c in calls] == ['claude-5.5-opus', 'gpt-6.2-sol']
    assert [a.served_tier for a in result.attempts] == ['pro', 'balanced']
    assert result.served_tier == 'balanced'


async def test_pro_after_balanced_answer_never_repeats_balanced() -> None:
    service, calls = _service(_settings(), lambda _, m: httpx.Response(503, json={}))
    with pytest.raises(ChatServiceError) as exc_info:
        await service.generate(
            SIMPLE, floor='fast', trigger='escalate', previous_served_tier='balanced'
        )
    assert [c['model'] for c in calls] == ['claude-5.5-opus']
    assert exc_info.value.status_code == 503
    assert [a.served_tier for a in exc_info.value.attempts] == ['pro']


@pytest.mark.parametrize(
    ('mode', 'previous', 'model'),
    [
        ('on', 'fast', 'gpt-6.2-sol'),
        ('on', 'balanced', 'claude-5.5-opus'),
        ('shadow', 'balanced', 'claude-5.5-opus'),
        ('off', 'balanced', 'claude-5.5-opus'),
    ],
)
async def test_escalation_steps_up_from_previously_served_tier(
    mode: str, previous: str, model: str
) -> None:
    service, calls = _service(_settings(router_mode=mode), lambda _, m: _ok(m))
    result = await service.generate(
        SIMPLE,
        floor='fast',
        trigger='escalate',
        previous_served_tier=previous,
    )
    assert [c['model'] for c in calls] == [model]
    assert result.new_floor == 'balanced'


async def test_escalation_after_fast_fallback_reaches_pro() -> None:
    def handler(_: httpx.Request, model: str) -> httpx.Response:
        return httpx.Response(503, json={}) if model == 'claude-5.5-haiku' else _ok(model)

    service, calls = _service(_settings(), handler)
    first = await service.generate(SIMPLE)
    assert first.served_tier == 'balanced'
    second = await service.generate(
        SIMPLE,
        floor=first.new_floor,
        trigger='escalate',
        previous_served_tier=first.served_tier,
    )
    assert [c['model'] for c in calls] == ['claude-5.5-haiku', 'gpt-6.2-sol', 'claude-5.5-opus']
    assert second.served_tier == 'pro'


async def test_auto_never_calls_pro_even_with_pro_floor() -> None:
    service, calls = _service(_settings(), lambda _, m: _ok(m))
    result = await service.generate(SIMPLE, floor='pro')
    assert [c['model'] for c in calls] == ['gpt-6.2-sol']
    assert (result.decided_tier, result.served_tier, result.new_floor) == (
        'balanced',
        'balanced',
        'balanced',
    )


async def test_empty_fast_model_uses_vendor_fallback() -> None:
    def handler(_: httpx.Request, model: str) -> httpx.Response:
        return httpx.Response(503, json={}) if model == 'gpt-6.2-sol' else _ok(model)

    service, calls = _service(_settings(chad_fast_model=''), handler)
    result = await service.generate(SIMPLE)
    assert [c['model'] for c in calls] == ['gpt-6.2-sol', 'claude-5.5-sonnet']
    assert calls[0]['timeout'] == 10.0
    assert result.model == 'claude-5.5-sonnet'
    assert result.decided_tier == 'fast'


async def test_versioned_provider_model_is_priced_by_requested_model() -> None:
    usage = {'prompt_tokens': 1000, 'completion_tokens': 100}
    service, _ = _service(_settings(), lambda _, m: _ok(f'{m}-20260101', usage))
    result = await service.generate(SIMPLE)
    assert result.attempts[0].model == 'claude-5.5-haiku-20260101'
    assert result.attempts[0].cost_rub == estimate_cost_rub('claude-5.5-haiku', 1000, 100, None)


async def test_no_fallback_when_deadline_is_nearly_spent() -> None:
    def handler(_: httpx.Request, model: str) -> httpx.Response:
        time.sleep(0.2)
        return httpx.Response(503, json={})

    service, calls = _service(_settings(chad_timeout_seconds=0.6), handler)
    with pytest.raises(ChatServiceError) as exc_info:
        await service.generate(SIMPLE)
    assert [c['model'] for c in calls] == ['claude-5.5-haiku']
    assert exc_info.value.code == 'chad_unavailable'
    assert len(exc_info.value.attempts) == 1


async def test_empty_content_keeps_billed_usage() -> None:
    usage = {'prompt_tokens': 1000, 'completion_tokens': 50}

    def handler(_: httpx.Request, model: str) -> httpx.Response:
        if model == 'claude-5.5-haiku':
            payload = {'model': model, 'choices': [{'message': {'content': ' '}}], 'usage': usage}
            return httpx.Response(200, json=payload)
        return _ok(model)

    service, _ = _service(_settings(), handler)
    result = await service.generate(SIMPLE)
    failed = result.attempts[0]
    assert (failed.status, failed.prompt_tokens, failed.completion_tokens) == ('error', 1000, 50)
    assert failed.cost_rub == estimate_cost_rub('claude-5.5-haiku', 1000, 50, None)
    assert failed.cost_rub is not None


async def test_demo_mode_records_routing_without_provider() -> None:
    result = await ChatService(settings=_settings(chat_mode='demo')).generate(SIMPLE)
    assert result.content.startswith('[Demo]')
    assert result.attempts[0].model == 'demo-fast'
    assert result.attempts[0].latency_ms == 0


def test_estimate_cost_rub() -> None:
    assert estimate_cost_rub('gpt-6.2-sol', 1_000_000, 0, None) == Decimal('272.000000')
    assert estimate_cost_rub('gpt-6.2-sol', 1_000_000, 1_000_000, 500_000) == Decimal('1502.800000')
    assert estimate_cost_rub('gpt-6.2-sol', None, None, None) is None
    assert estimate_cost_rub('unknown', 10, 10, 0) is None
    assert estimate_cost_rub('gpt-6.2-sol', 1_000_000, None, 0) is None
    assert estimate_cost_rub('gpt-6.2-sol', 1_000_000, 0, 2_000_000) == Decimal('13.600000')
    versioned = estimate_cost_rub(
        'claude-5.5-haiku-20260101', 1000, 100, None, fallback_model='claude-5.5-haiku'
    )
    assert versioned == estimate_cost_rub('claude-5.5-haiku', 1000, 100, None)
    assert versioned is not None


def test_telemetry_logger_emits_info_by_default() -> None:
    assert logging.getLogger('telemetry.attempts').isEnabledFor(logging.INFO)


async def test_generate_reply_shim_logs_attempts(caplog: pytest.LogCaptureFixture) -> None:
    service = ChatService(settings=_settings(chat_mode='demo'))
    await service.generate_reply(SIMPLE)
    assert [r.name for r in caplog.records] == ['telemetry.attempts']


def test_router_env_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('ROUTER_MODE', 'maybe')
    with pytest.raises(ValueError):
        load_settings()
    monkeypatch.setenv('ROUTER_MODE', 'shadow')
    monkeypatch.setenv('ROUTER_ROLLOUT_PERCENT', '101')
    with pytest.raises(ValueError):
        load_settings()
    monkeypatch.delenv('ROUTER_ROLLOUT_PERCENT')
    settings = load_settings()
    assert (settings.router_mode, settings.chad_fast_model) == ('shadow', 'claude-5.5-haiku')


async def test_shared_http_client_is_reused_and_not_closed() -> None:
    models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        models.append(json.loads(request.content)['model'])
        return _ok('gpt-6.2-sol')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as shared:
        service = ChatService(settings=_settings(router_mode='off'), http_client=shared)
        await service.generate(SIMPLE)
        await service.generate(SIMPLE)
        assert not shared.is_closed
    assert models == ['gpt-6.2-sol', 'gpt-6.2-sol']


def test_guest_chat_logs_metadata_only_attempts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv('DATABASE_URL', '')
    monkeypatch.setenv('CHAT_MODE', 'demo')
    app.dependency_overrides.clear()
    with caplog.at_level(logging.INFO, logger='telemetry.attempts'), TestClient(app) as client:
        resp = client.post('/api/chat', json={'messages': [{'role': 'user', 'content': 'Привет!'}]})
        container_client = client.portal.call(app.state.dishka_container.get, httpx.AsyncClient)
    assert resp.status_code == 200
    (line,) = [r.getMessage() for r in caplog.records if r.name == 'telemetry.attempts']
    record = json.loads(line)
    assert record['decided_tier'] == 'fast' and record['model'] == 'demo-fast'
    assert 'Привет' not in line
    assert container_client.is_closed


async def test_slow_but_successful_balanced_answer_is_not_cut() -> None:
    class SlowClient:
        def __init__(self) -> None:
            self.models: list[str] = []

        async def complete(self, messages, *, model, timeout_seconds):
            self.models.append(model)
            await asyncio.sleep(0.15)
            return ChadCompletion(
                content=f'ответ {model}',
                model=model,
                prompt_tokens=None,
                completion_tokens=None,
                cached_tokens=None,
                latency_ms=150,
            )

    settings = _settings(chad_timeout_seconds=0.22)
    client = SlowClient()
    service = ChatService(settings=settings, chad_client=client)
    result = await service.generate([{'role': 'user', 'content': '```py\nprint(1)\n```'}])
    assert client.models == ['gpt-6.2-sol']
    assert result.content == 'ответ gpt-6.2-sol'
    assert [a.status for a in result.attempts] == ['ok']


async def test_plain_bad_request_does_not_fall_back() -> None:
    service, calls = _service(_settings(), lambda *_: httpx.Response(400, json={}))
    code = [{'role': 'user', 'content': '```py\nprint(1)\n```'}]
    with pytest.raises(ChatServiceError) as exc_info:
        await service.generate(code)
    assert [c['model'] for c in calls] == ['gpt-6.2-sol']
    assert exc_info.value.code == 'chad_unavailable'


def test_escalation_is_capped_when_pro_model_equals_balanced() -> None:
    settings = _settings(chad_model='claude-5.5-opus', chad_pro_model='claude-5.5-opus')
    assert not can_escalate(settings, 'balanced', 'balanced', 'claude-5.5-opus')
    assert can_escalate(_settings(), 'balanced', 'balanced', 'gpt-6.2-sol')
    assert not can_escalate(_settings(), 'balanced', 'pro', 'claude-5.5-opus')


async def test_timeout_override_shrinks_generation_budget() -> None:
    service, calls = _service(_settings(), lambda _, m: _ok(m))
    await service.generate(SIMPLE, floor='balanced', timeout_seconds=3.0)
    assert calls[0]['timeout'] == 3.0
