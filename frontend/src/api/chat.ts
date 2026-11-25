import { apiRequest, ChatApiError } from './http';

export type ChatRole = 'user' | 'assistant';

export interface ChatMessage {
  role: ChatRole;
  content: string;
}

export interface ChatRequestPayload {
  messages: ChatMessage[];
  memory_limit?: number;
}

export interface ChatResponsePayload {
  message: ChatMessage;
}

export async function sendChatMessage(
  messages: ChatMessage[],
  memoryLimit?: number,
): Promise<ChatMessage> {
  const payload: ChatRequestPayload =
    memoryLimit !== undefined ? { messages, memory_limit: memoryLimit } : { messages };
  const parsed = await apiRequest<Partial<ChatResponsePayload> | null>('/api/chat', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const reply = parsed?.message;
  if (
    !reply ||
    reply.role !== 'assistant' ||
    typeof reply.content !== 'string' ||
    !reply.content.trim()
  ) {
    throw new ChatApiError('Получен некорректный ответ от сервера.');
  }

  return {
    role: 'assistant',
    content: reply.content,
  };
}
