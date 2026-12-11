'use client';

import { useEffect, useRef, useState } from 'react';
import { observer } from 'mobx-react-lite';

import { sendChatMessage } from '@/api';
import { logout, type Account } from '@/api/accounts';
import { savedChats } from '@/api/chats';
import { CHAT_SYNC_CHANNEL, ChatStore } from '@/stores';
import { ChatComposer } from './ChatComposer';
import { ChatSidebar } from './ChatSidebar';
import { MessageList } from './MessageList';
import styles from './Chat.module.css';

interface ChatViewProps {
  store?: ChatStore;
  account?: Account;
  onSignedOut?: () => void;
}

export const ChatView = observer(({ store: providedStore, account, onSignedOut }: ChatViewProps) => {
  // Created inside the effect: Strict Mode runs cleanup + setup again, so the channel the
  // store posts to is always the live one (or null), never a closed instance.
  const channelRef = useRef<BroadcastChannel | null>(null);
  const [store] = useState(
    () =>
      providedStore ??
      new ChatStore(sendChatMessage, account ? savedChats : undefined, onSignedOut, () => {
        try {
          channelRef.current?.postMessage({ type: 'changed' });
        } catch {
          // Closed channel: other tabs catch up on focus.
        }
      }),
  );
  const [signingOut, setSigningOut] = useState(false);
  const [logoutError, setLogoutError] = useState<string | null>(null);

  useEffect(() => {
    if (!account) return;
    const channel =
      typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel(CHAT_SYNC_CHANNEL) : null;
    channelRef.current = channel;
    const sync = () => void store.syncFromRemote();
    const onVisibility = () => {
      if (document.visibilityState === 'visible') sync();
    };
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('focus', sync);
    channel?.addEventListener('message', sync);
    return () => {
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('focus', sync);
      channel?.removeEventListener('message', sync);
      channel?.close();
      if (channelRef.current === channel) channelRef.current = null;
    };
  }, [account, store]);

  useEffect(() => {
    if (account) void store.loadChats();
  }, [account, store]);

  async function signOut() {
    if (signingOut || store.busy) return;
    setSigningOut(true);
    setLogoutError(null);
    try {
      await logout();
      onSignedOut?.();
    } catch (error) {
      setLogoutError(error instanceof Error ? error.message : 'Не удалось выйти из аккаунта.');
    } finally {
      setSigningOut(false);
    }
  }

  const activeChat = store.chats.find((chat) => chat.id === store.activeChatId);

  return (
    <div className={account ? styles.workspace : undefined}>
      {account && (
        <ChatSidebar account={account} store={store} signingOut={signingOut} onSignOut={() => void signOut()} />
      )}
      <main className={styles.shell}>
        <header className={styles.header}>
          <h1 className={styles.title}>{activeChat?.title ?? 'AI-ассистент'}</h1>
          {!account && (
            <button
              type="button"
              className={styles.newChatButton}
              disabled={store.busy || store.messages.length === 0}
              onClick={store.startNewChat}
            >
              Новый чат
            </button>
          )}
        </header>

        <MessageList store={store} />

        <div className={styles.composerDock}>
          {logoutError && <p className={styles.errorBanner} role="alert">{logoutError}</p>}
          {store.error && (
            <div className={styles.errorBanner} role="alert">
              <p className={styles.errorText}>{store.error}</p>
              {store.canRetry && (
                <button
                  type="button"
                  className={styles.retryButton}
                  disabled={signingOut}
                  onClick={store.retryLastAction}
                >
                  Повторить
                </button>
              )}
            </div>
          )}

          <ChatComposer store={store} disabled={signingOut} />
        </div>
      </main>
    </div>
  );
});
