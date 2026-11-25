'use client';

import { useId } from 'react';
import { observer } from 'mobx-react-lite';

import { MAX_MEMORY_LIMIT, MIN_MEMORY_LIMIT, type ChatStore } from '@/stores';
import styles from './Chat.module.css';

interface MemoryWindowControlProps {
  store: ChatStore;
  disabled?: boolean;
}

export function formatMessageCount(count: number): string {
  const mod100 = count % 100;
  const mod10 = count % 10;
  if (mod100 >= 11 && mod100 <= 14) return `${count} сообщений`;
  if (mod10 === 1) return `${count} сообщение`;
  if (mod10 >= 2 && mod10 <= 4) return `${count} сообщения`;
  return `${count} сообщений`;
}

export const MemoryWindowControl = observer(({ store, disabled }: MemoryWindowControlProps) => {
  const sliderId = useId();
  const fullHint =
    store.memoryLimit === 1
      ? 'Только текущее сообщение (без истории)'
      : store.messages.length === 0
        ? `В контекст попадёт до ${formatMessageCount(store.memoryLimit)}`
        : `В контексте: ${store.retainedHistoryCount} из ${store.messages.length} пред. + новое`;

  const shortHint =
    store.memoryLimit === 1
      ? 'без истории'
      : store.messages.length > 0
        ? `${store.retainedHistoryCount} из ${store.messages.length} пред.`
        : null;

  return (
    <div className={styles.memoryControl} title={fullHint}>
      <label htmlFor={sliderId} className={styles.memoryLabel}>
        Память
      </label>
      <input
        id={sliderId}
        type="range"
        className={styles.memorySlider}
        min={MIN_MEMORY_LIMIT}
        max={MAX_MEMORY_LIMIT}
        step={1}
        value={store.memoryLimit}
        disabled={disabled || store.busy}
        aria-valuetext={formatMessageCount(store.memoryLimit)}
        onChange={(event) => store.setMemoryLimit(Number(event.target.value))}
      />
      <output htmlFor={sliderId} className={styles.memoryValue}>
        {formatMessageCount(store.memoryLimit)}
      </output>
      {shortHint && <span className={styles.memoryHint}>· {shortHint}</span>}
    </div>
  );
});
