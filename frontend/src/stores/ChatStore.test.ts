import { describe, expect, test } from 'bun:test';

import { ChatApiError } from '@/api';
import type { ChatMessage } from '@/api';
import type { ChatDetail, ChatSummary, SavedMessage } from '@/api/chats';
import { ChatStore } from './ChatStore';

describe('ChatStore', () => {
  test('sends two consecutive messages and passes full dialogue history on turn 2', async () => {
    const calls: ChatMessage[][] = [];
    const store = new ChatStore(async (history) => {
      calls.push(history.map((item) => ({ ...item })));
      if (calls.length === 1) {
        return { role: 'assistant', content: 'Первый ответ ассистента' };
      }
      return { role: 'assistant', content: 'Второй ответ с учётом контекста' };
    });

    store.setInput('Первый вопрос');
    await store.sendMessage();

    expect(store.visibleMessages).toHaveLength(2);
    expect(store.visibleMessages[0].content).toBe('Первый вопрос');
    expect(store.visibleMessages[1].content).toBe('Первый ответ ассистента');
    expect(store.input).toBe('');
    expect(store.error).toBeNull();

    store.setInput('Уточняющий вопрос');
    await store.sendMessage();

    expect(calls).toHaveLength(2);
    expect(calls[0]).toEqual([{ role: 'user', content: 'Первый вопрос' }]);
    expect(calls[1]).toEqual([
      { role: 'user', content: 'Первый вопрос' },
      { role: 'assistant', content: 'Первый ответ ассистента' },
      { role: 'user', content: 'Уточняющий вопрос' },
    ]);
    expect(store.visibleMessages).toHaveLength(4);
    expect(store.visibleMessages[3].content).toBe('Второй ответ с учётом контекста');
  });

  test('ignores empty or whitespace-only input', async () => {
    let called = 0;
    const store = new ChatStore(async () => {
      called += 1;
      return { role: 'assistant', content: 'ok' };
    });

    store.setInput('   \n\t  ');
    expect(store.canSubmit).toBe(false);
    await store.sendMessage();

    expect(called).toBe(0);
    expect(store.visibleMessages).toHaveLength(0);
    expect(store.isLoading).toBe(false);
  });

  test('blocks duplicate submission while request is in flight', async () => {
    let resolvePending: ((msg: ChatMessage) => void) | null = null;
    let calls = 0;

    const store = new ChatStore(
      () =>
        new Promise<ChatMessage>((resolve) => {
          calls += 1;
          resolvePending = resolve;
        }),
    );

    store.setInput('Вопрос в обработке');
    const firstPromise = store.sendMessage();

    expect(store.isLoading).toBe(true);
    expect(store.canSubmit).toBe(false);
    expect(store.pendingMessage?.content).toBe('Вопрос в обработке');
    expect(store.visibleMessages).toHaveLength(1);

    store.setInput('Повторная попытка');
    await store.sendMessage();
    expect(calls).toBe(1);

    resolvePending!({ role: 'assistant', content: 'Готово' });
    await firstPromise;

    expect(store.isLoading).toBe(false);
    expect(store.pendingMessage).toBeNull();
    expect(store.visibleMessages).toHaveLength(2);
  });

  test('shows error, preserves question without duplicates, and retries cleanly', async () => {
    let attempt = 0;
    const payloads: ChatMessage[][] = [];

    const store = new ChatStore(async (history) => {
      attempt += 1;
      payloads.push(history.map((item) => ({ ...item })));
      if (attempt === 1) {
        throw new Error('Сервис временно недоступен');
      }
      return { role: 'assistant', content: 'Ответ после повтора' };
    });

    store.setInput('Сохраняемый вопрос');
    await store.sendMessage();

    expect(store.isLoading).toBe(false);
    expect(store.error).toBe('Сервис временно недоступен');
    expect(store.input).toBe('Сохраняемый вопрос');
    expect(store.visibleMessages).toHaveLength(0);

    await store.sendMessage();

    expect(attempt).toBe(2);
    expect(payloads[1]).toEqual([{ role: 'user', content: 'Сохраняемый вопрос' }]);
    expect(store.error).toBeNull();
    expect(store.input).toBe('');
    expect(store.visibleMessages).toHaveLength(2);
    expect(store.visibleMessages[0].content).toBe('Сохраняемый вопрос');
    expect(store.visibleMessages[1].content).toBe('Ответ после повтора');
  });
});

test('retries a saved turn with the same IDs and restores history on a fresh store', async () => {
  const creates: string[] = [];
  const sends: string[] = [];
  const chat = { id: '', title: 'Привет', revision: 1, updated_at: '2026-11-26T12:00:00Z' };
  const detail = {
    chat,
    messages: [
      { id: 'saved-user', role: 'user' as const, content: 'Привет' },
      { id: 'saved-assistant', role: 'assistant' as const, content: 'Ответ' },
    ],
  };
  const storage = {
    list: async () => [chat],
    get: async () => detail,
    rename: async () => chat,
    delete: async () => {},
    create: async (id: string) => {
      creates.push(id);
      if (creates.length === 1) throw new Error('Ответ на создание потерян');
      chat.id = id;
      return chat;
    },
    send: async (_chatId: string, id: string) => {
      sends.push(id);
      if (sends.length === 1) throw new Error('Ответ на отправку потерян');
      return detail;
    },
    escalate: async () => detail,
  };
  const store = new ChatStore(undefined, storage);
  store.setInput('Привет');

  await store.sendMessage();
  expect(store.input).toBe('Привет');
  await store.sendMessage();
  expect(store.input).toBe('Привет');
  expect(store.visibleMessages).toHaveLength(0);
  await store.sendMessage();

  expect(creates).toHaveLength(2);
  expect(creates[0]).toBe(creates[1]);
  expect(sends).toHaveLength(2);
  expect(sends[0]).toBe(sends[1]);
  expect(store.messages).toEqual(detail.messages);
  expect(store.chats).toEqual([chat]);

  const reopened = new ChatStore(undefined, storage);
  await reopened.loadChats();
  expect(reopened.activeChatId).toBe(chat.id);
  expect(reopened.messages).toEqual(detail.messages);
});


const T = '2026-11-26T12:00:00Z';
const summary = (revision: number, id = 'chat-1'): ChatSummary => ({
  id,
  title: 'Чат',
  revision,
  updated_at: T,
});
const turn = (n: number, answer = `Ответ ${n}`): SavedMessage[] => [
  { id: `t${n}-user`, turn_id: `t${n}`, position: n, role: 'user', content: `Вопрос ${n}` },
  { id: `t${n}-assistant`, turn_id: `t${n}`, position: n, role: 'assistant', content: answer },
];

type Call = [string, ...unknown[]];
function makeStorage(overrides: Partial<Record<string, (...args: never[]) => unknown>> = {}) {
  const calls: Call[] = [];
  const base = {
    list: async (): Promise<ChatSummary[]> => [summary(1)],
    create: async (): Promise<ChatSummary> => summary(0),
    get: async (): Promise<ChatDetail> => ({ chat: summary(1), messages: turn(1) }),
    rename: async (): Promise<ChatSummary> => summary(1),
    delete: async (): Promise<void> => {},
    send: async (): Promise<ChatDetail> => ({ chat: summary(2), messages: [] }),
    escalate: async (): Promise<ChatDetail> => ({ chat: summary(2), messages: [] }),
    ...overrides,
  };
  const storage = Object.fromEntries(
    Object.entries(base).map(([name, fn]) => [
      name,
      (...args: unknown[]) => {
        calls.push([name, ...args]);
        return (fn as (...a: unknown[]) => unknown)(...args);
      },
    ]),
  ) as unknown as typeof base;
  return { storage, calls };
}

async function openedStore(storage: ReturnType<typeof makeStorage>['storage']) {
  const store = new ChatStore(undefined, storage);
  await store.loadChats();
  return store;
}

describe('ChatStore server memory (ADR-0003)', () => {
  test('guest mode sends the full history and takes contextStartIndex from the server', async () => {
    const calls: ChatMessage[][] = [];
    const store = new ChatStore(async (history) => {
      calls.push(history);
      return { role: 'assistant', content: `Ответ ${calls.length}`, context_start_index: calls.length > 2 ? 2 : 0 };
    });
    for (const q of ['1', '2', '3']) {
      store.setInput(q);
      await store.sendMessage();
    }
    expect(calls[2]).toHaveLength(5);
    expect(store.messages).toHaveLength(6);
    expect(store.contextStartIndex).toBe(2);
  });
});

describe('ChatStore saved chat deltas (ADR-0001, ADR-0005)', () => {
  test('sends expected_revision, merges delta and reloads on a revision gap', async () => {
    let sends = 0;
    const { storage, calls } = makeStorage({
      send: async () => {
        sends += 1;
        return sends === 1
          ? { chat: summary(2), messages: turn(2), previous_revision: 1, is_delta: true, context_start_index: null, can_escalate: true }
          : { chat: summary(5), messages: turn(5), previous_revision: 4, is_delta: true };
      },
      get: async (_id: string, after?: number) =>
        after === undefined && sends === 2
          ? { chat: summary(5), messages: [...turn(1), ...turn(2), ...turn(4), ...turn(5)], context_start_index: 2 }
          : { chat: summary(1), messages: turn(1), context_start_index: 0 },
    });
    const store = await openedStore(storage);
    expect(store.activeRevision).toBe(1);

    store.setInput('Вопрос 2');
    await store.sendMessage();
    expect(calls.find((c) => c[0] === 'send')?.slice(3)).toEqual(['Вопрос 2', 1]);
    expect(store.messages.map((m) => m.id)).toEqual(['t1-user', 't1-assistant', 't2-user', 't2-assistant']);
    expect(store.activeRevision).toBe(2);
    expect(store.canEscalate).toBe(true);
    expect(store.contextStartIndex).toBe(0);

    store.setInput('Вопрос 5');
    await store.sendMessage();
    expect(calls.at(-1)).toEqual(['get', 'chat-1']);
    expect(store.messages).toHaveLength(8);
    expect(store.activeRevision).toBe(5);
    expect(store.contextStartIndex).toBe(2);
  });

  test('on 409 keeps the draft, pulls the other tab delta and resends over the new revision', async () => {
    let sends = 0;
    const { storage, calls } = makeStorage({
      send: async () => {
        sends += 1;
        if (sends === 1) throw new ChatApiError('Чат изменился', 409, 'chat_changed');
        return { chat: summary(3), messages: turn(3), previous_revision: 2, is_delta: true };
      },
      get: async (_id: string, after?: number) =>
        after === undefined
          ? { chat: summary(1), messages: turn(1) }
          : { chat: summary(2), messages: turn(2), context_start_index: null, is_delta: true },
    });
    const store = await openedStore(storage);
    store.setInput('Мой черновик');
    await store.sendMessage();

    expect(store.input).toBe('Мой черновик');
    expect(store.error).toContain('другой вкладке');
    expect(calls.at(-1)).toEqual(['get', 'chat-1', 1]);
    expect(store.messages).toHaveLength(4);
    expect(store.activeRevision).toBe(2);

    await store.sendMessage();
    expect(calls.at(-1)?.slice(0, 1).concat(calls.at(-1)?.slice(3) ?? [])).toEqual(['send', 'Мой черновик', 2]);
    expect(store.messages).toHaveLength(6);
    expect(store.activeRevision).toBe(3);
    expect(store.input).toBe('');
  });

  test('on 404 drops the deleted chat, refreshes the list and keeps the draft', async () => {
    let deleted = false;
    const { storage } = makeStorage({
      list: async () => (deleted ? [summary(1, 'other')] : [summary(1)]),
      send: async () => {
        deleted = true;
        throw new ChatApiError('Чат не найден', 404, 'chat_not_found');
      },
    });
    const store = await openedStore(storage);
    store.setInput('Не потеряй меня');
    await store.sendMessage();

    expect(store.activeChatId).toBeNull();
    expect(store.messages).toEqual([]);
    expect(store.activeRevision).toBe(0);
    expect(store.chats.map((c) => c.id)).toEqual(['other']);
    expect(store.input).toBe('Не потеряй меня');
  });

  test('escalateLastTurn reuses attemptId after a network failure and replaces the answer in place', async () => {
    let attempts = 0;
    const { storage, calls } = makeStorage({
      get: async () => ({ chat: summary(1), messages: turn(1), can_escalate: true }),
      escalate: async () => {
        attempts += 1;
        if (attempts === 1) throw new ChatApiError('Нет сети');
        return {
          chat: summary(2),
          messages: [turn(1, 'Глубокий ответ')[1]],
          previous_revision: 1, is_delta: true,
          can_escalate: false,
          context_start_index: null,
        };
      },
    });
    const store = await openedStore(storage);
    expect(store.canEscalate).toBe(true);

    await store.escalateLastTurn();
    expect(store.error).toBe('Нет сети');
    expect(store.canRetry).toBe(true);
    store.retryLastAction();
    while (store.isEscalating) await Promise.resolve();

    const escalations = calls.filter((c) => c[0] === 'escalate');
    expect(escalations).toHaveLength(2);
    expect(escalations[0][2]).toBe('t1');
    expect(escalations[0][3]).toBe(escalations[1][3]);
    expect(escalations[1][4]).toBe(1);
    expect(store.messages).toHaveLength(2);
    expect(store.messages[1].content).toBe('Глубокий ответ');
    expect(store.activeRevision).toBe(2);
    expect(store.canEscalate).toBe(false);
    expect(store.isEscalating).toBe(false);
  });

  test('syncFromRemote loads only the delta when the list shows a newer revision', async () => {
    let revision = 1;
    const { storage, calls } = makeStorage({
      list: async () => [summary(revision)],
      get: async (_id: string, after?: number) =>
        after === undefined
          ? { chat: summary(1), messages: turn(1) }
          : { chat: summary(2), messages: turn(2), previous_revision: null, is_delta: true, context_start_index: null },
    });
    const store = await openedStore(storage);

    await store.syncFromRemote();
    expect(calls.filter((c) => c[0] === 'get')).toHaveLength(1);

    revision = 2;
    await store.syncFromRemote();
    expect(calls.at(-1)).toEqual(['get', 'chat-1', 1]);
    expect(store.messages).toHaveLength(4);
    expect(store.activeRevision).toBe(2);
  });

  test('escalation 409 already_max_tier syncs state without offering a broken retry', async () => {
    const { storage } = makeStorage({
      get: async (_id: string, after?: number) =>
        after === undefined
          ? { chat: summary(1), messages: turn(1), can_escalate: true }
          : { chat: summary(2), messages: [turn(1, 'Pro ответ')[1]], can_escalate: false, is_delta: true },
      escalate: async () => {
        throw new ChatApiError('Потолок', 409, 'already_max_tier');
      },
    });
    const store = await openedStore(storage);
    await store.escalateLastTurn();

    expect(store.error).toContain('самой мощной моделью');
    expect(store.canRetry).toBe(false);
    expect(store.canEscalate).toBe(false);
    expect(store.messages[1].content).toBe('Pro ответ');
  });
});

describe('ChatStore review regressions', () => {
  test('a full snapshot replay brings in the other tab turn instead of a gapped delta', async () => {
    const { storage } = makeStorage({
      send: async () => ({ chat: summary(2), messages: [...turn(1), ...turn(2)], is_delta: false }),
      get: async () => ({ chat: summary(0), messages: [] }),
      list: async () => [summary(0)],
    });
    const store = await openedStore(storage);
    store.setInput('Вопрос 1');
    await store.sendMessage();
    expect(store.messages.map((m) => m.id)).toEqual(['t1-user', 't1-assistant', 't2-user', 't2-assistant']);
    expect(store.activeRevision).toBe(2);
  });

  test('out-of-order sync replies never roll the chat back', async () => {
    const pending: Array<(d: ChatDetail) => void> = [];
    let revision = 1;
    const { storage, calls } = makeStorage({
      list: async () => [summary(revision)],
      get: (_id: string, after?: number) =>
        after === undefined
          ? Promise.resolve({ chat: summary(1), messages: turn(1), can_escalate: true })
          : new Promise<ChatDetail>((resolve) => pending.push(resolve)),
    });
    const store = await openedStore(storage);
    revision = 3;
    const first = store.syncFromRemote();
    const second = store.syncFromRemote();
    await second;
    while (pending.length === 0) await Promise.resolve();
    expect(calls.filter((c) => c[0] === 'get')).toHaveLength(2);

    // A concurrent reply at revision 3 lands first, then a stale revision 2 one.
    await (store as unknown as { applyDelta: (...a: unknown[]) => Promise<void> }).applyDelta(
      storage, 'chat-1',
      { chat: summary(3), messages: [turn(1, 'Pro')[1]], previous_revision: 1, is_delta: true, can_escalate: false },
    );
    pending[0]({ chat: summary(2), messages: [turn(1, 'Balanced')[1]], is_delta: true, can_escalate: true });
    await first;
    expect(store.activeRevision).toBe(3);
    expect(store.messages[1].content).toBe('Pro');
    expect(store.canEscalate).toBe(false);
  });

  test('a stale list reply does not reset a chat created meanwhile', async () => {
    let releaseList: (v: ChatSummary[]) => void = () => {};
    let lists = 0;
    const { storage } = makeStorage({
      list: () => {
        lists += 1;
        return lists === 1 ? Promise.resolve([]) : new Promise<ChatSummary[]>((r) => { releaseList = r; });
      },
      create: async () => summary(0),
      send: async () => ({ chat: summary(1), messages: turn(1), previous_revision: 0, is_delta: true }),
    });
    const store = await openedStore(storage);
    const sync = store.syncFromRemote();
    store.setInput('Вопрос 1');
    await store.sendMessage();
    releaseList([]);
    await sync;
    expect(store.activeChatId).toBe('chat-1');
    expect(store.messages).toHaveLength(2);
  });

  test('a throwing notify channel does not fail a saved send', async () => {
    const { storage, calls } = makeStorage({
      list: async () => [],
      create: async () => summary(0),
      send: async () => ({ chat: summary(1), messages: turn(1), previous_revision: 0, is_delta: true }),
    });
    const store = new ChatStore(undefined, storage, undefined, () => {
      throw new Error('This BroadcastChannel is closed');
    });
    await store.loadChats();
    store.setInput('Вопрос 1');
    await store.sendMessage();
    expect(calls.filter((c) => c[0] === 'send')).toHaveLength(1);
    expect(store.error).toBeNull();
    expect(store.input).toBe('');
    expect(store.messages).toHaveLength(2);
  });

  test('retry after a failed escalation repeats the escalation, not the draft', async () => {
    let attempts = 0;
    const { storage, calls } = makeStorage({
      get: async () => ({ chat: summary(1), messages: turn(1), can_escalate: true }),
      escalate: async () => {
        attempts += 1;
        if (attempts === 1) throw new ChatApiError('Нет сети');
        return { chat: summary(2), messages: [turn(1, 'Глубже')[1]], previous_revision: 1, is_delta: true };
      },
    });
    const store = await openedStore(storage);
    store.setInput('Незаконченный черновик');
    await store.escalateLastTurn();
    expect(store.canRetry).toBe(true);
    store.retryLastAction();
    while (store.isEscalating) await Promise.resolve();
    expect(calls.filter((c) => c[0] === 'send')).toHaveLength(0);
    expect(calls.filter((c) => c[0] === 'escalate')).toHaveLength(2);
    expect(store.input).toBe('Незаконченный черновик');
  });

  test('guest history is trimmed to whole recent turns under the server limit', async () => {
    const sizes: number[] = [];
    const store = new ChatStore(async (history) => {
      sizes.push(history.length);
      return { role: 'assistant', content: 'ok', context_start_index: 0 };
    });
    for (let i = 0; i < 205; i += 1) {
      store.setInput(`q${i}`);
      await store.sendMessage();
    }
    expect(store.error).toBeNull();
    expect(Math.max(...sizes) <= 399).toBe(true);
    expect(sizes.at(-1)! % 2).toBe(1);
  });

  test('deleting a newly created chat in another tab resets draftId so the next send creates a fresh chat', async () => {
    const createdIds: string[] = [];
    let remoteDeleted = false;
    const { storage } = makeStorage({
      list: async () => (remoteDeleted ? [] : createdIds.length ? [summary(1, createdIds.at(-1)!)] : []),
      create: async (id: string) => {
        if (remoteDeleted && id === createdIds[0]) {
          throw new ChatApiError('Чат не найден.', 404, 'chat_not_found');
        }
        createdIds.push(id);
        return summary(0, id);
      },
      send: async (chatId: string) => ({
        chat: summary(1, chatId),
        messages: turn(1),
        previous_revision: 0,
        is_delta: true,
      }),
    });
    const store = new ChatStore(undefined, storage);
    store.setInput('Первое сообщение');
    await store.sendMessage();
    expect(createdIds).toHaveLength(1);

    remoteDeleted = true;
    await store.syncFromRemote();
    expect(store.activeChatId).toBeNull();

    store.setInput('Сообщение в новый чат');
    await store.sendMessage();
    expect(store.error).toBeNull();
    expect(createdIds).toHaveLength(2);
    expect(createdIds[1] === createdIds[0]).toBe(false);
  });

  test('escalation 409 operation_in_flight preserves attemptId for idempotent retry', async () => {
    let attempts = 0;
    const { storage, calls } = makeStorage({
      get: async () => ({ chat: summary(1), messages: turn(1), can_escalate: true }),
      escalate: async () => {
        attempts += 1;
        if (attempts === 1) {
          throw new ChatApiError('В работе', 409, 'operation_in_flight');
        }
        return {
          chat: summary(2),
          messages: [turn(1, 'Готовый ответ')[1]],
          previous_revision: 1,
          is_delta: true,
          can_escalate: false,
        };
      },
    });
    const store = await openedStore(storage);
    await store.escalateLastTurn();
    expect(store.canRetry).toBe(true);
    store.retryLastAction();
    while (store.isEscalating) await Promise.resolve();

    const escalations = calls.filter((c) => c[0] === 'escalate');
    expect(escalations).toHaveLength(2);
    expect(escalations[0][3]).toBe(escalations[1][3]);
    expect(store.messages[1].content).toBe('Готовый ответ');
  });

  test('typing a follow-up while a send fails preserves the new draft and retries the failed turn cleanly', async () => {
    let calls = 0;
    let rejectFirst: (err: Error) => void = () => {};
    const store = new ChatStore((history) => {
      calls += 1;
      if (calls === 1) {
        return new Promise((_, reject) => {
          rejectFirst = reject;
        });
      }
      return Promise.resolve({
        role: 'assistant',
        content: `Ответ на: ${history.at(-1)?.content}`,
        context_start_index: 0,
      });
    });

    store.setInput('Первый вопрос');
    const inFlight = store.sendMessage();
    store.setInput('Черновик следующего вопроса');
    rejectFirst(new ChatApiError('Сбой сети'));
    await inFlight;

    expect(store.input).toBe('Черновик следующего вопроса');
    expect(store.canRetry).toBe(true);

    store.retryLastAction();
    while (store.isLoading) await Promise.resolve();

    expect(store.messages).toHaveLength(2);
    expect(store.messages[0].content).toBe('Первый вопрос');
    expect(store.input).toBe('Черновик следующего вопроса');
  });
});
