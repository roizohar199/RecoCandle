import { createRoot } from 'react-dom/client';
import './styles.css';

const root = createRoot(document.getElementById('root')!);
if (new URLSearchParams(location.search).get('view') === 'entry-drift') {
  const { default: EntryDriftStudy } = await import('./EntryDriftStudy');
  root.render(<EntryDriftStudy />);
} else {
  const health = await fetch('/api/health').then((response) => response.json()).catch(() => ({ profile: 'lean' }));
  const { default: App } = health.profile === 'lean' ? await import('./LeanApp') : await import('./App');
  root.render(<App />);
}
