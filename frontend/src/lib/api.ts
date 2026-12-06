// Shared API, auth token, data-state telemetry, and formatting helpers.

export const AUTH_TOKEN_KEY = 'ledgerflow_auth_token';

export interface DataStateMetadata {
  status: 'fresh' | 'partial' | 'empty' | 'stale';
  retrieved_at: string;
  latest_source_event_at: string | null;
  latest_ingested_at: string | null;
  total_source_transactions: number;
  unavailable_fields: string[];
  stale_fields: string[];
  provenance_notes: string[];
}

export interface DataStatusSnapshot {
  retrievedAt: string | null;
  latestSourceEventAt: string | null;
  status: 'fresh' | 'partial' | 'empty' | 'stale' | 'error' | 'idle';
  errorMessage: string | null;
}

type DataStateListener = (snapshot: DataStatusSnapshot) => void;

const listeners = new Set<DataStateListener>();
let currentSnapshot: DataStatusSnapshot = {
  retrievedAt: null,
  latestSourceEventAt: null,
  status: 'idle',
  errorMessage: null,
};

export function subscribeDataState(listener: DataStateListener): () => void {
  listeners.add(listener);
  listener(currentSnapshot);
  return () => {
    listeners.delete(listener);
  };
}

export function publishDataState(state?: DataStateMetadata | null): void {
  currentSnapshot = {
    retrievedAt: state?.retrieved_at || new Date().toISOString(),
    latestSourceEventAt: state?.latest_source_event_at || null,
    status: state?.status || 'fresh',
    errorMessage: null,
  };
  listeners.forEach((fn) => fn(currentSnapshot));
}

export function publishDataError(errorMessage: string): void {
  currentSnapshot = {
    ...currentSnapshot,
    status: 'error',
    errorMessage,
  };
  listeners.forEach((fn) => fn(currentSnapshot));
}

export function getStoredAuthToken(): string | null {
  try {
    if (typeof window === 'undefined') return null;
    return localStorage.getItem(AUTH_TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setStoredAuthToken(token: string | null): void {
  try {
    if (typeof window === 'undefined') return;
    if (token) {
      localStorage.setItem(AUTH_TOKEN_KEY, token);
    } else {
      localStorage.removeItem(AUTH_TOKEN_KEY);
    }
  } catch {
    // ignore storage errors
  }
}

export async function apiFetch(input: RequestInfo | URL, init: RequestInit = {}): Promise<Response> {
  const token = getStoredAuthToken();
  const headers = new Headers(init.headers || undefined);
  if (token && !headers.has('Authorization')) {
    headers.set('Authorization', `Bearer ${token}`);
  }
  const res = await fetch(input, {
    ...init,
    credentials: 'include',
    headers,
  });
  if (res.status === 401 && typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent('ledgerflow:auth-expired'));
  }
  return res;
}

export function fmt_usd(v: number | null | undefined): string {
  if (v == null || isNaN(v)) return '—';
  return new Intl.NumberFormat('en-US', {
    style: 'currency',
    currency: 'USD',
    maximumFractionDigits: 2,
  }).format(v);
}

export function timeAgo(iso: string | null | undefined): string {
  if (!iso) return '';
  const diff = Math.floor((Date.now() - new Date(iso).getTime()) / 1000);
  if (diff < 5) return 'just now';
  if (diff < 60) return `${diff}s ago`;
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  return `${Math.floor(diff / 3600)}h ago`;
}

export const CHART_LEGEND = {
  labels: {
    color: '#94a3b8',
    font: { size: 11, family: "'Inter', sans-serif" },
    padding: 16,
    usePointStyle: true,
    pointStyleWidth: 7,
  },
} as const;
