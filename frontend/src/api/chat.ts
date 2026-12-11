import { apiRequest, ChatApiError, jsonRequest } from './http';

export type ChatRole = 'user' | 'assistant';

export interface ChatMessage {
  role: ChatRole;
  content: string;
}

export interface ChatRequestPayload {
  messages: ChatMessage[];
}

export interface ChatResponsePayload {
  message: ChatMessage;
  context_start_index?: number | null;
}

export type ChatReply = ChatMessage & { context_start_index?: number };

export async function sendChatMessage(
  messages: ChatMessage[],
): Promise<ChatReply> {
  const parsed = await apiRequest<Partial<ChatResponsePayload> | null>(
    '/api/chat',
    jsonRequest('POST', { messages } satisfies ChatRequestPayload),
  );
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
    context_start_index: parsed?.context_start_index ?? 0,
  };
}
