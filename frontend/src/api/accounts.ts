import { apiRequest, jsonRequest } from './http';

export interface Account {
  email: string;
  display_name: string;
}

export interface Credentials {
  email: string;
  password: string;
}

export function getHealth(): Promise<{ accounts_enabled: boolean }> {
  return apiRequest('/api/health');
}

export function getAccount(): Promise<Account> {
  return apiRequest('/api/auth/me');
}

export function login(credentials: Credentials): Promise<Account> {
  return apiRequest('/api/auth/login', jsonRequest('POST', credentials));
}

export function register(credentials: Credentials & { display_name: string }): Promise<Account> {
  return apiRequest('/api/auth/register', jsonRequest('POST', credentials));
}

export function logout(): Promise<void> {
  return apiRequest('/api/auth/logout', { method: 'POST' });
}
