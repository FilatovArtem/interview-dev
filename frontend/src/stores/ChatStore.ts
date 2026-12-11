import { makeAutoObservable, runInAction } from 'mobx';

import { ChatApiError, sendChatMessage } from '@/api';
import type { ChatMessage, ChatReply } from '@/api';
import type { ChatDetail, ChatSummary, SavedMessage, savedChats } from '@/api/chats';

export interface UiChatMessage extends ChatMessage {
  id: string;
  turn_id?: string;
  position?: number;
}

export type SendChatFn = (messages: ChatMessage[]) => Promise<ChatReply>;

export const CHAT_SYNC_CHANNEL = 'chad-chat-sync';
// Guest requests stay under the server limits (400 messages, 1 000 000 chars; ADR-0005 п. 5).
const GUEST_MAX_MESSAGES = 399;
const GUEST_MAX_CHARS = 900_000;
const GUEST_MAX_ASSISTANT_CHARS = 100_000;

type Storage = typeof savedChats;

export class ChatStore {
  messages: UiChatMessage[] = [];
  pendingMessage: UiChatMessage | null = null;
  input = '';
  isLoading = false;
  contextStartIndex = 0;
  activeRevision = 0;
  isNavigating = false;
  error: string | null = null;
  navigationError: string | null = null;
  chats: ChatSummary[] = [];
  activeChatId: string | null = null;

  private sequence = 0;
  private draftId: string | null = null;
  private failedTurn: { id: string; content: string } | null = null;
  private isSyncing = false;
  private pendingSync = false;

  constructor(
    private readonly sendChat: SendChatFn = sendChatMessage,
    private readonly storage?: typeof savedChats,
    private readonly onUnauthorized?: () => void,
    private readonly notify?: () => void,
  ) {
    makeAutoObservable<
      ChatStore,
      'sendChat' | 'storage' | 'onUnauthorized' | 'notify' | 'sequence' | 'isSyncing' | 'pendingSync'
    >(
      this,
      {
        sendChat: false,
        storage: false,
        onUnauthorized: false,
        notify: false,
        sequence: false,
        isSyncing: false,
        pendingSync: false,
      },
      { autoBind: true },
    );
  }

  get visibleMessages(): UiChatMessage[] {
    return this.pendingMessage ? [...this.messages, this.pendingMessage] : this.messages;
  }

  get busy(): boolean {
    return this.isLoading || this.isNavigating;
  }

  get canSubmit(): boolean {
    return !this.busy && this.input.trim().length > 0;
  }

  setInput(value: string): void {
    this.input = value;
  }

  async loadChats(): Promise<void> {
    await this.navigate(async (storage) => {
      const chats = await storage.list();
      const active = chats.find((chat) => chat.id === this.activeChatId);
      runInAction(() => {
        this.chats = chats;
        if (this.activeChatId && !active) {
          this.resetActiveChat();
          this.clearDraft();
        }
      });
      const next = active ?? chats[0];
      if (!next || (!active && this.input)) return;
      const detail = await storage.get(next.id);
      runInAction(() => {
        if (active) {
          this.applySnapshot(detail);
        } else {
          this.openChat(detail);
        }
      });
    });
  }

  async selectChat(id: string): Promise<void> {
    if (id === this.activeChatId) return;
    await this.navigate(async (storage) => {
      const detail = await storage.get(id);
      runInAction(() => this.openChat(detail));
    });
  }

  startNewChat(): void {
    if (this.busy) return;
    this.clearDraft();
    this.navigationError = null;
    this.resetActiveChat();
  }

  async renameChat(id: string, title: string): Promise<void> {
    await this.navigate(async (storage) => {
      const chat = await storage.rename(id, title);
      runInAction(() => this.updateChat(chat));
      this.safeNotify();
    });
  }

  async deleteChat(id: string): Promise<void> {
    await this.navigate(async (storage) => {
      await storage.delete(id);
      runInAction(() => {
        this.chats = this.chats.filter((chat) => chat.id !== id);
        if (id === this.activeChatId) {
          this.clearDraft();
          this.resetActiveChat();
        }
      });
      this.safeNotify();
    });
  }

  async sendMessage(): Promise<void> {
    if (!this.canSubmit) return;

    const content = this.input.trim();
    const turnId =
      this.failedTurn?.content === content
        ? this.failedTurn.id
        : this.storage
          ? crypto.randomUUID()
          : this.nextId();
    const userMessage: UiChatMessage = { id: turnId, role: 'user', content };

    this.pendingMessage = userMessage;
    this.input = '';
    this.error = null;
    this.isLoading = true;

    let chatId: string | null = null;
    try {
      if (this.storage) {
        const storage = this.storage;
        chatId = await this.ensureChat(storage);
        const detail = await storage.send(chatId, turnId, content, this.activeRevision);
        await this.applyDelta(storage, chatId, detail);
        this.safeNotify();
      } else {
        const { history, offset } = guestHistory([...this.messages, userMessage]);
        const { context_start_index, ...reply } = await this.sendChat(history);
        runInAction(() => {
          this.messages.push(userMessage, { ...reply, id: this.nextId() });
          this.contextStartIndex = offset + (context_start_index ?? 0);
        });
      }
      runInAction(() => { this.failedTurn = null; });
    } catch (err) {
      runInAction(() => {
        this.failedTurn = { id: turnId, content };
        this.input = content;
        this.error = this.describeError(err, 'Не удалось получить ответ. Попробуйте ещё раз.');
      });
      if (chatId) await this.recoverFromConflict(err, chatId);
    } finally {
      runInAction(() => {
        this.pendingMessage = null;
        this.isLoading = false;
      });
    }
  }

  /** Pull changes made in other tabs or devices. */
  async syncFromRemote(): Promise<void> {
    const storage = this.storage;
    if (!storage || this.busy) return;
    if (this.isSyncing) {
      this.pendingSync = true;
      return;
    }
    this.isSyncing = true;
    const chatId = this.activeChatId;
    try {
      const chats = await storage.list();
      // The list was taken before any send/new chat started meanwhile: it is stale for that.
      if (this.busy || this.activeChatId !== chatId) return;
      const active = chats.find((chat) => chat.id === chatId);
      runInAction(() => {
        this.chats = chats;
        if (chatId && !active) {
          this.resetActiveChat();
          this.failedTurn = null;
          this.draftId = null;
        }
      });
      if (chatId && active && (active.revision ?? 0) > this.activeRevision) {
        await this.syncActiveChat(storage, chatId);
      }
    } catch (err) {
      this.describeError(err, '');
    } finally {
      this.isSyncing = false;
      if (this.pendingSync) {
        this.pendingSync = false;
        void this.syncFromRemote();
      }
    }
  }

  private async syncActiveChat(storage: Storage, chatId: string): Promise<void> {
    const cursor = this.activeRevision;
    const detail = await storage.get(chatId, cursor);
    await this.applyDelta(storage, chatId, detail, cursor);
  }

  /**
   * Applies a server reply in revision order. A full snapshot replaces the chat; a delta is
   * merged only if it continues exactly from the revision we hold (`previous_revision`, or
   * the `after_position` cursor it was requested with), otherwise the full chat is reloaded.
   */
  private async applyDelta(
    storage: Storage,
    chatId: string,
    detail: ChatDetail,
    cursor?: number,
  ): Promise<void> {
    if (this.activeChatId !== chatId || detail.chat.revision < this.activeRevision) return;
    if (!detail.is_delta) {
      runInAction(() => this.applySnapshot(detail));
      return;
    }
    const from = detail.previous_revision ?? cursor;
    if (from !== this.activeRevision) {
      const full = await storage.get(chatId);
      runInAction(() => {
        if (this.activeChatId === chatId && full.chat.revision >= this.activeRevision) {
          this.applySnapshot(full);
        }
      });
      return;
    }
    runInAction(() => {
      this.messages = mergeMessages(this.messages, detail.messages);
      this.activeRevision = detail.chat.revision ?? this.activeRevision;
      if (typeof detail.context_start_index === 'number') {
        this.contextStartIndex = detail.context_start_index;
      }
      this.updateChat(detail.chat);
    });
  }

  private async recoverFromConflict(err: unknown, chatId: string): Promise<void> {
    const storage = this.storage;
    if (!storage || !(err instanceof ChatApiError)) return;
    try {
      if (err.status === 409) {
        runInAction(() => {
          this.error = 'Чат изменился в другой вкладке. Мы загрузили новые сообщения — отправьте ещё раз.';
        });
        await this.syncActiveChat(storage, chatId);
      } else if (err.status === 404) {
        runInAction(() => {
          this.resetActiveChat();
          this.failedTurn = null;
          this.draftId = null;
          this.error = 'Чат был удалён. Сообщение сохранено — его можно отправить в новый чат.';
        });
        const chats = await storage.list();
        runInAction(() => { this.chats = chats; });
      }
    } catch (syncErr) {
      this.describeError(syncErr, '');
    }
  }

  private async ensureChat(storage: typeof savedChats): Promise<string> {
    if (this.activeChatId) return this.activeChatId;
    const id = this.draftId ?? crypto.randomUUID();
    runInAction(() => { this.draftId = id; });
    const chat = await storage.create(id);
    runInAction(() => {
      this.activeChatId = chat.id;
      this.activeRevision = chat.revision ?? 0;
      this.contextStartIndex = 0;
      this.updateChat(chat);
    });
    this.safeNotify();
    return chat.id;
  }

  private async navigate(action: (storage: typeof savedChats) => Promise<void>): Promise<void> {
    if (!this.storage || this.busy) return;
    this.isNavigating = true;
    this.navigationError = null;
    try {
      await action(this.storage);
    } catch (err) {
      runInAction(() => {
        this.navigationError = this.describeError(err, 'Не удалось загрузить или изменить чат.');
      });
    } finally {
      runInAction(() => { this.isNavigating = false; });
    }
  }

  private openChat(detail: ChatDetail): void {
    this.clearDraft();
    this.activeChatId = detail.chat.id;
    this.applySnapshot(detail);
  }

  private applySnapshot(detail: ChatDetail): void {
    this.messages = detail.messages;
    this.activeRevision = detail.chat.revision ?? 0;
    this.contextStartIndex = detail.context_start_index ?? 0;
    this.updateChat(detail.chat);
  }

  private resetActiveChat(): void {
    this.activeChatId = null;
    this.messages = [];
    this.activeRevision = 0;
    this.contextStartIndex = 0;
  }

  private updateChat(chat: ChatSummary): void {
    this.chats = [chat, ...this.chats.filter((item) => item.id !== chat.id)].sort(
      (a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at),
    );
  }

  private clearDraft(): void {
    this.input = '';
    this.error = null;
    this.failedTurn = null;
    this.draftId = null;
  }

  /** Cross-tab notification is best effort: it must never fail a completed operation. */
  private safeNotify(): void {
    try {
      this.notify?.();
    } catch {
      // A closed or unavailable channel only delays other tabs until focus.
    }
  }

  private describeError(error: unknown, fallback: string): string {
    if (error instanceof ChatApiError && error.status === 401) this.onUnauthorized?.();
    return error instanceof Error && error.message.trim() ? error.message : fallback;
  }

  private nextId(): string {
    this.sequence += 1;
    return `msg-${this.sequence}`;
  }
}

function mergeMessages(current: UiChatMessage[], incoming: SavedMessage[]): UiChatMessage[] {
  const merged = [...current];
  for (const message of incoming) {
    const index = merged.findIndex((item) => item.id === message.id);
    if (index >= 0) merged[index] = message;
    else merged.push(message);
  }
  return merged;
}

/** Newest whole turns within the guest limits; `offset` maps the server index back. */
function guestHistory(messages: UiChatMessage[]): { history: ChatMessage[]; offset: number } {
  const capped = messages.map(({ role, content }) => ({
    role,
    content:
      role === 'assistant' && content.length > GUEST_MAX_ASSISTANT_CHARS
        ? content.slice(0, GUEST_MAX_ASSISTANT_CHARS)
        : content,
  }));
  let offset = Math.max(0, capped.length - GUEST_MAX_MESSAGES);
  let chars = capped.slice(offset).reduce((sum, m) => sum + m.content.length, 0);
  while (chars > GUEST_MAX_CHARS && offset + 2 < capped.length) {
    chars -= capped[offset].content.length + capped[offset + 1].content.length;
    offset += 2;
  }
  return { history: capped.slice(offset), offset };
}
