import { create } from 'zustand';
import type { Snapshot } from './model';

export type Language = 'en' | 'he';
interface Connection {
  snapshot: Snapshot | null;
  connected: boolean;
  auth: 'checking' | 'signed-out' | 'signed-in';
  language: Language;
  setLanguage: (language: Language) => void;
}
export const useDesk = create<Connection>((set) => ({
  snapshot: null,
  connected: false,
  auth: 'checking',
  language: localStorage.getItem('aht-language') === 'he' ? 'he' : 'en',
  setLanguage: (language) => {
    localStorage.setItem('aht-language', language);
    set({ language });
  },
}));

export async function api<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch('/api' + path, options);
  if (response.status === 401 && path !== '/session') {
    useDesk.setState({ auth: 'signed-out', snapshot: null, connected: false });
  }
  if (!response.ok) {
    const problem = await response.json().catch(() => ({}));
    throw new Error(typeof problem.detail === 'string' ? problem.detail :
      Array.isArray(problem.detail) ? problem.detail.map((item: { loc: string[]; msg: string }) =>
        [item.loc.at(-1), item.msg].join(' — ')).join(', ') : 'Request failed');
  }
  return response.json() as Promise<T>;
}

export function json(method: string, payload: unknown): RequestInit {
  return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) };
}

export function connect() {
  let active = true;
  let socket: WebSocket | undefined;
  let timer: ReturnType<typeof setTimeout>;
  function open() {
    if (!active) return;
    const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    socket = new WebSocket(scheme + '//' + location.host + '/api/stream');
    socket.onmessage = ({ data }) => {
      if (active) useDesk.setState({ snapshot: JSON.parse(data) as Snapshot, connected: true });
    };
    socket.onclose = () => {
      if (active) {
        useDesk.setState({ connected: false });
        void api<Snapshot>('/state').catch(() => {});
        timer = setTimeout(open, 2000);
      }
    };
  }
  open();
  return () => {
    active = false;
    clearTimeout(timer);
    socket?.close();
    useDesk.setState({ connected: false });
  };
}
