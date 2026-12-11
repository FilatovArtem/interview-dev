import type { ChatMessage } from './chat';
import { apiRequest, jsonRequest } from './http';

export interface ChatSummary {
  id: string;
  title: string;
  revision: number;
  updated_at: string;
}

export interface SavedMessage extends ChatMessage {
  id: string;
  turn_id?: string;
  position?: number;
}

export interface ChatDetail {
  chat: ChatSummary;
  messages: SavedMessage[];
  context_start_index?: number | null;
  can_escalate?: boolean;
  previous_revision?: number | null;
  /** true: `messages` is a tail; false/absent: the whole chat. */
  is_delta?: boolean;
}

export const savedChats = {
  list: () => apiRequest<ChatSummary[]>('/api/chats'),
  create: (id: string) => apiRequest<ChatSummary>('/api/chats', jsonRequest('POST', { id })),
  get: (id: string, afterPosition?: number) =>
    apiRequest<ChatDetail>(
      afterPosition === undefined
        ? `/api/chats/${id}`
        : `/api/chats/${id}?after_position=${afterPosition}`,
    ),
  rename: (id: string, title: string) =>
    apiRequest<ChatSummary>(`/api/chats/${id}`, jsonRequest('PATCH', { title })),
  delete: (id: string) => apiRequest<void>(`/api/chats/${id}`, { method: 'DELETE' }),
  send: (chatId: string, id: string, content: string, expectedRevision: number) =>
    apiRequest<ChatDetail>(
      `/api/chats/${chatId}/messages`,
      jsonRequest('POST', { id, content, expected_revision: expectedRevision, delta: true }),
    ),
  escalate: (chatId: string, turnId: string, attemptId: string, expectedRevision: number) =>
    apiRequest<ChatDetail>(
      `/api/chats/${chatId}/turns/${turnId}/escalate`,
      jsonRequest('POST', { attempt_id: attemptId, expected_revision: expectedRevision, delta: true }),
    ),
};
