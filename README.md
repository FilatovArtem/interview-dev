<img src="assets/icon.svg" width="64" height="64" alt="">

# interview_dev

Стартовый веб-чат с AI-ассистентом для технического интервью. С PostgreSQL приложение поддерживает регистрацию, вход и сохранение личных чатов. При пустом `DATABASE_URL` доступен текстовый чат с историей в памяти страницы.

## Поток запроса

```text
ChatView / ChatComposer (frontend/src/components/chat/)
  → ChatStore (frontend/src/stores/ChatStore.ts)
  → Next.js same-origin proxy /api/* (frontend/next.config.ts)
  → POST /api/chats/{id}/messages и ChatStorage (с PostgreSQL)
    или POST /api/chat (диалог в памяти)
  → ChatService (backend/services/chat.py)
  → ChadClient (backend/integrations/chad.py) или локальный demo-режим
```

## Требования

- [Bun](https://bun.sh/) (управление пакетами и запуск фронтенда)
- [uv](https://docs.astral.sh/uv/) и Python 3.12+ (управление окружением и запуск бэкенда)

## Быстрый старт (demo-режим по умолчанию)

По умолчанию приложение работает с `CHAT_MODE=demo`: бэкенд возвращает предсказуемые локальные ответы через тот же контракт `POST /api/chat` и проверяет передачу истории диалога.

### 1. Запуск бэкенда (`backend/`)

```bash
cd backend
uv sync --locked
uv run uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

После запуска API доступен на `http://127.0.0.1:8000`. `GET /api/health` показывает режим приложения и наличие настройки PostgreSQL.

### 2. Запуск фронтенда (`frontend/`)

В отдельном терминале:

```bash
cd frontend
bun install --frozen-lockfile
bun run dev
```

Откройте `http://127.0.0.1:3000` (или `http://localhost:3000`). Next.js проксирует same-origin запросы из браузера на `BACKEND_URL` (по умолчанию `http://127.0.0.1:8000`).

## Аккаунты и сохранённые чаты

Для локального запуска нужен PostgreSQL и отдельная база проекта. Например, если локальная роль уже имеет право создавать базы:

```bash
createdb -h 127.0.0.1 interview_chat
```

Создайте `.env` из `.env.example`, если файла ещё нет, и добавьте свой DSN:

```dotenv
DATABASE_URL=postgresql+asyncpg://127.0.0.1/interview_chat
```

Если сервер требует отдельную роль и пароль, используйте DSN вида
`postgresql+asyncpg://имя:пароль@127.0.0.1:5432/interview_chat`.
Примените миграции из `backend/` перед запуском или перезапуском API:

```bash
uv run --locked alembic upgrade head
uv run --locked alembic check
```

Откройте приложение, нажмите «Создать аккаунт» и отправьте первое сообщение.
Чат появится в боковой панели. Из неё можно переключать диалоги, переименовывать и удалять их.
Для HTTPS установите `SESSION_COOKIE_SECURE=true`. Для локального HTTP оставьте `false`.

`/api/auth/{register,login,me,logout}` управляет сессией в HttpOnly cookie.
`/api/chats` возвращает чаты текущего пользователя и создаёт новый чат.
`/api/chats/{id}` читает, переименовывает или удаляет чат.
`POST /api/chats/{id}/messages` принимает UUID хода и текст вопроса, загружает контекст из БД
и возвращает сохранённую переписку. UUID позволяет повторить запрос после сбоя без дубля в истории.
При включённом PostgreSQL исходный `POST /api/chat` тоже требует входа.

Миграция `0002` добавляет журнал вызовов модели `turn_attempts`, закреплённый уровень
маршрутизации `chats.route_tier` и аренду генерации `chats.in_flight_operation_id/in_flight_until`.

Параметры синхронизации вкладок (ADR-0001, ADR-0005):

- `expected_revision` в теле `POST .../messages`: ревизия чата, которую видит клиент. Если чат
  ушёл вперёд или в нём уже идёт генерация, сервер отвечает `409 chat_changed` до вызова модели.
- `delta: true`: ответ содержит только созданный ход и `previous_revision`, а не весь чат.
- `GET /api/chats/{id}?after_position=N`: только ходы после ревизии `N`.
- `is_delta` в ответе: `true` для частичного среза, `false` для полного снимка. Повтор уже
  сохранённого хода после чужой записи возвращает полный снимок.
- `POST /api/chats/{id}/turns/{turn_id}/escalate` с `{"attempt_id": "<uuid>"}` заново отвечает на
  последний ход моделью уровнем выше («Ответить глубже»). Повтор с тем же `attempt_id`
  идемпотентен. На потолке сервер отвечает `409 already_max_tier`.

Бэкенд использует один асинхронный пул SQLAlchemy на процесс. Dishka выдаёт `AsyncSession`
на запрос, а сервисы управляют транзакциями через `session.begin()`. Историю читаем перед
вызовом модели, затем в отдельной транзакции проверяем версию чата и сохраняем пару
«вопрос — ответ». Если параллельный запрос успел изменить чат, сервер вернёт `409`,
и повторная отправка возьмёт обновлённую историю.

## Реальный режим (`CHAT_MODE=chad`)

В реальном режиме бэкенд отправляет запросы в публичный API Chad (`POST https://ask.chadgpt.ru/api/v1/chat/completions`) с параметрами `model`, `messages` и `stream: false`. Серверный ключ `CHAD_API_KEY` передаётся только с бэкенда в заголовке `Authorization: Bearer ...` и никогда не попадает в браузер.

1. Если в репозитории ещё нет `.env`, скопируйте шаблон в корень:

   ```bash
   cp .env.example .env
   ```

2. Укажите параметры в `.env`:

   ```dotenv
   CHAT_MODE=chad
   CHAD_API_KEY=ваш_ключ_chad
   CHAD_MODEL=gpt-6.2-sol
   CHAD_API_BASE_URL=https://ask.chadgpt.ru/api/v1
   CHAD_TIMEOUT_SECONDS=30
   ```

   Актуальные ID доступных текстовых моделей можно проверить запросом к API:

   ```bash
   curl -H "Authorization: Bearer $CHAD_API_KEY" https://ask.chadgpt.ru/api/v1/models
   ```

   Маршрутизация моделей (необязательно, значения по умолчанию в `.env.example`):

   | Переменная | Назначение |
   | --- | --- |
   | `CHAD_FAST_MODEL` | Быстрая модель для простых ходов (пусто — не используется) |
   | `CHAD_FALLBACK_MODEL` | Запасная модель уровня `balanced`, если `CHAD_MODEL` недоступна |
   | `CHAD_PRO_MODEL` | Модель для «Ответить глубже»; совпадение с `CHAD_MODEL` отключает кнопку |
   | `ROUTER_MODE` | `on`, `shadow` (только телеметрия) или `off` |
   | `ROUTER_ROLLOUT_PERCENT` | Доля пользователей (0..100) в экспериментальной группе роутера |

3. Перезапустите бэкенд. Если при `CHAT_MODE=chad` не заданы `CHAD_API_KEY` или `CHAD_MODEL`, сервер вернёт понятную ошибку конфигурации (`HTTP 500`, `code: "configuration_error"`).

> Реальные `.env`-файлы исключены из Git через `.gitignore`. Не коммитьте ключи в репозиторий.

## Контракт `POST /api/chat` для диалога в памяти

Запрос:

```json
{
  "messages": [
    { "role": "user", "content": "Привет!" }
  ]
}
```

Ответ (`200 OK`):

```json
{
  "message": {
    "role": "assistant",
    "content": "Здравствуйте! Чем могу помочь?"
  }
}
```

Ошибки возвращаются в формате `{"detail": "...", "code": "..."}`.

## Карта кода

| Область | Где смотреть |
| --- | --- |
| Страница и UI-компоненты чата | [frontend/app/page.tsx](frontend/app/page.tsx), [frontend/src/components/chat/](frontend/src/components/chat/) |
| Состояние диалога и повторы (MobX) | [frontend/src/stores/ChatStore.ts](frontend/src/stores/ChatStore.ts) |
| Вызов API и same-origin прокси | [frontend/src/api/chat.ts](frontend/src/api/chat.ts), [frontend/next.config.ts](frontend/next.config.ts) |
| Конфигурация и точка входа FastAPI | [backend/config.py](backend/config.py), [backend/main.py](backend/main.py) |
| Контроллеры и Pydantic-схемы | [backend/controllers/](backend/controllers/) |
| Аккаунты и хранение чатов | [backend/services/accounts.py](backend/services/accounts.py), [backend/services/chat_storage.py](backend/services/chat_storage.py) |
| Сессии, модели и миграции | [backend/db.py](backend/db.py), [backend/models/](backend/models/), [backend/alembic/](backend/alembic/) |
| Сервис диалога и demo/chad логика | [backend/services/chat.py](backend/services/chat.py) |
| HTTP-клиент публичного API Chad | [backend/integrations/chad.py](backend/integrations/chad.py) |

## Проверки и сборка

```bash
# Бэкенд: тесты и линтер
cd backend && uv run pytest -v && uv run ruff check .

# Фронтенд: юнит-тесты стора, проверка типов и продакшен-сборка
cd frontend && bun test && bun run type-check && bun run build
```

Для тестов интеграции создайте отдельную БД и примените ту же миграцию. Из `backend/`:

```bash
createdb -h 127.0.0.1 interview_chat_test
export TEST_DATABASE_URL=postgresql+asyncpg://127.0.0.1/interview_chat_test
DATABASE_URL="$TEST_DATABASE_URL" uv run --locked alembic upgrade head
uv run --locked pytest -v
```
