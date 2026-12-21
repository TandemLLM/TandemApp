import { draft } from './settings-draft';

const CHAT_LAST = 'qse.chat.last';
const PLAYGROUND_DRAFT = 'qse.playground.draft';
const CHAT_DRAFT_PREFIX = 'qse.chat.draft.';

const clearListeners = new Set<() => void>();

/** Run a cleanup callback whenever account-scoped drafts are cleared (sign-out or account switch). */
export function onAccountDraftsCleared(fn: () => void): () => void {
  clearListeners.add(fn);
  return () => {
    clearListeners.delete(fn);
  };
}

/** Forget account-scoped drafts when the session ends or the account changes.
 *  The settings draft is memory-only; the other drafts live in origin-wide localStorage. */
export function clearAccountDrafts(): void {
  draft.clear();
  for (const fn of clearListeners) fn();
  try {
    const keys: string[] = [];
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i);
      if (!key) continue;
      if (key === CHAT_LAST || key === PLAYGROUND_DRAFT || key.startsWith(CHAT_DRAFT_PREFIX)) keys.push(key);
    }
    for (const key of keys) localStorage.removeItem(key);
  } catch {
    // A blocked store cannot retain anything new; the in-memory draft is already cleared.
  }
}
