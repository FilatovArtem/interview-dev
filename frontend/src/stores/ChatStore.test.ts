import { describe, expect, test } from 'bun:test';

import type { ChatMessage } from '@/api';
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
  const chat = { id: '', title: 'Привет', updated_at: '2026-11-26T12:00:00Z' };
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

describe('ChatStore sliding window memory', () => {
  test('slices outgoing history to the last N messages while keeping full UI transcript', async () => {
    const calls: Array<{ history: ChatMessage[]; memoryLimit?: number }> = [];
    const store = new ChatStore(async (history, memoryLimit) => {
      calls.push({ history: history.map((item) => ({ ...item })), memoryLimit });
      return { role: 'assistant', content: `Ответ ${calls.length}` };
    });

    store.setMemoryLimit(3);

    store.setInput('Первый');
    await store.sendMessage();
    store.setInput('Второй');
    await store.sendMessage();
    store.setInput('Третий');
    await store.sendMessage();

    expect(calls[0]).toEqual({
      history: [{ role: 'user', content: 'Первый' }],
      memoryLimit: 3,
    });
    expect(calls[1]).toEqual({
      history: [
        { role: 'user', content: 'Первый' },
        { role: 'assistant', content: 'Ответ 1' },
        { role: 'user', content: 'Второй' },
      ],
      memoryLimit: 3,
    });
    expect(calls[2]).toEqual({
      history: [
        { role: 'user', content: 'Второй' },
        { role: 'assistant', content: 'Ответ 2' },
        { role: 'user', content: 'Третий' },
      ],
      memoryLimit: 3,
    });
    expect(store.visibleMessages).toHaveLength(6);
    expect(store.memoryWindowStartIndex).toBe(4);
    expect(store.retainedHistoryCount).toBe(2);

    store.setMemoryLimit(1);
    expect(store.memoryWindowStartIndex).toBe(6);
    expect(store.retainedHistoryCount).toBe(0);

    store.setInput('Четвёртый');
    await store.sendMessage();

    expect(calls[3]).toEqual({
      history: [{ role: 'user', content: 'Четвёртый' }],
      memoryLimit: 1,
    });
    expect(store.visibleMessages).toHaveLength(8);
  });

  test('clamps memoryLimit and forwards it to saved chat storage', async () => {
    const sentLimits: Array<number | undefined> = [];
    const chat = { id: 'chat-1', title: 'Чат', updated_at: '2026-11-26T12:00:00Z' };
    const storage = {
      list: async () => [chat],
      get: async () => ({ chat, messages: [] }),
      rename: async () => chat,
      delete: async () => {},
      create: async () => chat,
      send: async (_chatId: string, _id: string, content: string, memoryLimit?: number) => {
        sentLimits.push(memoryLimit);
        return {
          chat,
          messages: [
            { id: 'u1', role: 'user' as const, content },
            { id: 'a1', role: 'assistant' as const, content: 'Ок' },
          ],
        };
      },
    };

    const store = new ChatStore(undefined, storage);
    store.setMemoryLimit(0);
    expect(store.memoryLimit).toBe(1);
    store.setMemoryLimit(999);
    expect(store.memoryLimit).toBe(20);
    store.setMemoryLimit(4);
    expect(store.memoryLimit).toBe(4);

    store.setInput('Проверка');
    await store.sendMessage();

    expect(sentLimits).toEqual([4]);
  });
});
