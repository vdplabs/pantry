import type { ModelInfo } from '@/types';

/** Short alias-first label for pickers (OpenAI id / first alias / package id). */
export function modelLabel(m: Pick<ModelInfo, 'id' | 'alias' | 'aliases' | 'label' | 'package_id'> | undefined | null): string {
  if (!m) return '';
  if (m.label && m.label.trim()) return m.label.trim();
  if (m.alias && m.alias.trim()) return m.alias.trim();
  const first = m.aliases?.find(a => a && a.trim());
  if (first) return first.trim();
  return m.id || m.package_id || '';
}

/** Prefer ready packs with short intent-style ids ahead of long local package names. */
export function sortModelsForPicker<T extends ModelInfo>(models: T[]): T[] {
  return [...models].sort((a, b) => {
    const ar = a.weights_ready ? 0 : 1;
    const br = b.weights_ready ? 0 : 1;
    if (ar !== br) return ar - br;
    const al = modelLabel(a);
    const bl = modelLabel(b);
    const aIntent = al.includes('.') ? 1 : 0;
    const bIntent = bl.includes('.') ? 1 : 0;
    if (aIntent !== bIntent) return aIntent - bIntent;
    return al.localeCompare(bl);
  });
}

export function formatContext(n?: number): string {
  const v = Number(n) || 0;
  if (v >= 1000) {
    const k = v / 1000;
    return (k >= 100 ? Math.round(k) : Number(k.toFixed(k % 1 ? 1 : 0))) + 'k';
  }
  return String(v || '—');
}
