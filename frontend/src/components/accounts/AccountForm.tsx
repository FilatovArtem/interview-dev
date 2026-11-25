'use client';

import { useState, type FormEvent } from 'react';

import { login, register, type Account } from '@/api/accounts';
import styles from './Accounts.module.css';

export function AccountForm({ onSuccess }: { onSuccess: (account: Account) => void }) {
  const [registering, setRegistering] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const fields = new FormData(event.currentTarget);
    const credentials = {
      email: String(fields.get('email')).trim(),
      password: String(fields.get('password')),
    };
    setPending(true);
    setError(null);
    try {
      const account = registering
        ? await register({ ...credentials, display_name: String(fields.get('display_name')) })
        : await login(credentials);
      onSuccess(account);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось войти.');
    } finally {
      setPending(false);
    }
  }

  return (
    <main className={styles.page}>
      <section className={styles.panel} aria-labelledby="account-title">
        <h1 id="account-title">{registering ? 'Создать аккаунт' : 'Войти в AI-ассистент'}</h1>
        <form key={String(registering)} className={styles.fields} onSubmit={submit}>
          {registering && (
            <label>
              Имя
              <input name="display_name" autoComplete="name" required maxLength={80} disabled={pending} />
            </label>
          )}
          <label>
            Email
            <input name="email" type="email" autoComplete="email" required maxLength={254} disabled={pending} />
          </label>
          <label>
            Пароль
            <input
              name="password"
              type="password"
              autoComplete={registering ? 'new-password' : 'current-password'}
              required
              minLength={registering ? 8 : 1}
              maxLength={128}
              disabled={pending}
            />
          </label>
          {error && <p role="alert" className={styles.error}>{error}</p>}
          <button className={styles.primary} type="submit" disabled={pending}>
            {pending ? 'Подождите…' : registering ? 'Зарегистрироваться' : 'Войти'}
          </button>
        </form>
        <button
          className={styles.secondary}
          type="button"
          disabled={pending}
          onClick={() => {
            setRegistering(!registering);
            setError(null);
          }}
        >
          {registering ? 'Уже есть аккаунт? Войти' : 'Создать аккаунт'}
        </button>
      </section>
    </main>
  );
}
