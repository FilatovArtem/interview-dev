'use client';

import { useEffect, useRef, type FormEvent, type KeyboardEvent } from 'react';
import { observer } from 'mobx-react-lite';

import type { ChatStore } from '@/stores';
import { MemoryWindowControl } from './MemoryWindowControl';
import styles from './Chat.module.css';

const MAX_TEXTAREA_HEIGHT = 180;

interface ChatComposerProps {
  store: ChatStore;
  disabled?: boolean;
}

export const ChatComposer = observer(({ store, disabled }: ChatComposerProps) => {
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    const nextHeight = Math.min(el.scrollHeight, MAX_TEXTAREA_HEIGHT);
    el.style.height = `${nextHeight}px`;
    el.style.overflowY = el.scrollHeight > MAX_TEXTAREA_HEIGHT ? 'auto' : 'hidden';
  }, [store.input]);

  const handleSubmit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    if (!disabled) void store.sendMessage();
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>): void => {
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      if (!disabled) void store.sendMessage();
    }
  };

  return (
    <form className={styles.composer} onSubmit={handleSubmit}>
      <textarea
        ref={textareaRef}
        className={styles.textarea}
        value={store.input}
        onChange={(event) => store.setInput(event.target.value)}
        onKeyDown={handleKeyDown}
        placeholder="Введите сообщение… (Enter — отправить, Shift+Enter — новая строка)"
        aria-label="Сообщение"
        rows={1}
        maxLength={20000}
        disabled={disabled || store.busy}
      />
      <div className={styles.composerFooter}>
        <MemoryWindowControl store={store} disabled={disabled} />
        <button
          type="submit"
          className={styles.sendButton}
          disabled={disabled || !store.canSubmit}
        >
          {store.isLoading ? 'Отправка…' : 'Отправить'}
        </button>
      </div>
    </form>
  );
});
