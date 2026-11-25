export class ChatApiError extends Error {
  constructor(
    message: string,
    public readonly status?: number,
    public readonly code?: string,
  ) {
    super(message);
    this.name = 'ChatApiError';
  }
}

export async function apiRequest<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;

  try {
    response = await fetch(path, { ...init, credentials: 'same-origin', cache: 'no-store' });
  } catch {
    throw new ChatApiError(
      'Не удалось подключиться к серверу. Проверьте, что backend запущен, и попробуйте снова.',
    );
  }

  let data: unknown = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }

  if (!response.ok) {
    const errorRecord =
      data && typeof data === 'object' ? (data as Record<string, unknown>) : null;
    const detail =
      errorRecord && typeof errorRecord.detail === 'string' && errorRecord.detail.trim()
        ? errorRecord.detail
        : 'Сервер временно недоступен. Попробуйте отправить сообщение ещё раз.';
    const code = errorRecord && typeof errorRecord.code === 'string' ? errorRecord.code : undefined;
    throw new ChatApiError(detail, response.status, code);
  }

  return data as T;
}

export function jsonRequest(method: 'POST' | 'PATCH', body: object): RequestInit {
  return {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  };
}
