'use client';

import { Fragment, useEffect, useRef } from 'react';
import { observer } from 'mobx-react-lite';

import type { ChatStore } from '@/stores';
import styles from './Chat.module.css';

interface MessageListProps {
  store: ChatStore;
}

export const MessageList = observer(({ store }: MessageListProps) => {
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const messages = store.visibleMessages;
  const contextStart = store.contextStartIndex;
  const lastAssistantId = store.canEscalate ? store.lastAssistantMessage?.id : undefined;

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' });
  }, [messages.length, store.isLoading]);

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
            const showDividerBefore =
              contextStart > 0 && index === contextStart && message !== store.pendingMessage;
            return (
              <Fragment key={message.id}>
                {showDividerBefore && (
                  <div className={styles.memoryDivider} role="separator">
                    <span>Выше — в кратком контексте · ниже — дословно</span>
                  </div>
                )}
                <article
                  className={`${styles.messageRow} ${isUser ? styles.userRow : styles.assistantRow}`}
                >
                  <span className={styles.roleLabel}>{isUser ? 'Вы' : 'Ассистент'}</span>
                  <div
                    className={`${styles.bubble} ${isUser ? styles.userBubble : styles.assistantBubble}`}
                  >
                    {message.content}
                  </div>
                </article>
                {message.id === lastAssistantId && (
                  <div className={styles.messageActions}>
                    <button
                      type="button"
                      className={styles.escalateButton}
                      disabled={store.busy}
                      onClick={() => void store.escalateLastTurn()}
                    >
                      {store.isEscalating ? 'Улучшаем ответ…' : 'Ответить глубже'}
                    </button>
                  </div>
                )}
              </Fragment>
            );
          })}
        </>
      )}

      {store.isLoading && (
        <div className={styles.statusRow} role="status" aria-live="polite">
          <span className={styles.statusDot} aria-hidden="true" />
          <span>Ассистент готовит ответ…</span>
        </div>
      )}

      <div className={styles.bottomAnchor} ref={bottomRef} />
    </section>
  );
});
