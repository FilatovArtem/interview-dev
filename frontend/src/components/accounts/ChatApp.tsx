'use client';

import { useEffect, useState } from 'react';

import { ChatApiError } from '@/api';
import { getAccount, getHealth, type Account } from '@/api/accounts';
import { ChatView } from '../chat';
import { AccountForm } from './AccountForm';
import styles from './Accounts.module.css';

type AppState =
  | { screen: 'loading' | 'guest' | 'login' }
  | { screen: 'account'; account: Account }
  | { screen: 'error'; message: string };

export function ChatApp() {
  const [state, setState] = useState<AppState>({ screen: 'loading' });
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let active = true;

    async function bootstrap() {
      try {
        const health = await getHealth();
        if (!health.accounts_enabled) {
          if (active) setState({ screen: 'guest' });
          return;
        }
        const account = await getAccount();
        if (active) setState({ screen: 'account', account });
      } catch (error) {
        if (!active) return;
        if (error instanceof ChatApiError && error.status === 401) {
          setState({ screen: 'login' });
        } else {
          const message = error instanceof Error ? error.message : 'Не удалось открыть чат.';
          setState({ screen: 'error', message });
        }
      }
    }

    void bootstrap();
    return () => { active = false; };
  }, [attempt]);

  switch (state.screen) {
    case 'guest':
      return <ChatView key="guest" />;
    case 'account':
      return (
        <ChatView
          key={state.account.email}
          account={state.account}
          onSignedOut={() => setState({ screen: 'login' })}
        />
      );
    case 'login':
      return <AccountForm onSuccess={(account) => setState({ screen: 'account', account })} />;
    case 'loading':
      return <main className={styles.page}><p role="status">Загрузка…</p></main>;
    case 'error':
      return (
        <main className={styles.page}>
          <section className={styles.panel}>
            <p role="alert">{state.message}</p>
            <button
              type="button"
              className={styles.primary}
              onClick={() => {
                setState({ screen: 'loading' });
                setAttempt(attempt + 1);
              }}
            >
              Повторить
            </button>
          </section>
        </main>
      );
  }
}
