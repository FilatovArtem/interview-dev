'use client';

import { Fragment, useEffect, useRef } from 'react';
import { observer } from 'mobx-react-lite';

import type { ChatStore } from '@/stores';
import { formatMessageCount } from './MemoryWindowControl';
import styles from './Chat.module.css';

interface MessageListProps {
  store: ChatStore;
}

export const MessageList = observer(({ store }: MessageListProps) => {
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const messages = store.visibleMessages;
  const windowStart = store.memoryWindowStartIndex;

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' });
  }, [messages.length, store.isLoading]);

  const dividerLabel =
    store.memoryLimit === 1 && !store.pendingMessage
      ? 'Выше — вне памяти · следующий запрос без истории'
      : `Граница окна памяти · последние ${formatMessageCount(store.memoryLimit)}`;

  return (
    <section className={styles.feed} aria-label="История диалога">
      {messages.length === 0 ? (
        <div className={styles.emptyState}>
          Задайте вопрос или опишите задачу, чтобы начать диалог.
        </div>
      ) : (
        <>
          {messages.map((message, index) => {
            const isUser = message.role === 'user';
            const isOutOfMemory = index < windowStart;
            const showDividerBefore = windowStart > 0 && index === windowStart;
            return (
              <Fragment key={message.id}>
                {showDividerBefore && (
                  <div className={styles.memoryDivider} role="separator">
                    <span>{dividerLabel}</span>
                  </div>
                )}
                <article
                  className={`${styles.messageRow} ${isUser ? styles.userRow : styles.assistantRow} ${
                    isOutOfMemory ? styles.messageOutOfMemory : ''
                  }`}
                >
                  <span className={styles.roleLabel}>{isUser ? 'Вы' : 'Ассистент'}</span>
                  <div
                    className={`${styles.bubble} ${isUser ? styles.userBubble : styles.assistantBubble}`}
                  >
                    {message.content}
                  </div>
                </article>
              </Fragment>
            );
          })}
          {windowStart === messages.length && messages.length > 0 && (
            <div className={styles.memoryDivider} role="separator">
              <span>{dividerLabel}</span>
            </div>
          )}
        </>
      )}

      {store.isLoading && (
        <div className={styles.statusRow} role="status" aria-live="polite">
          <span className={styles.statusDot} aria-hidden="true" />
          <span>Ассистент готовит ответ…</span>
        </div>
      )}

      <div ref={bottomRef} />
    </section>
  );
});
