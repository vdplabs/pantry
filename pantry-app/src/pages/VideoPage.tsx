import React, { useCallback, useMemo, useState } from 'react';
import { FiFilm, FiLoader, FiPlay, FiRefreshCw } from 'react-icons/fi';
import { useApp } from '@/context/AppContext';
import api from '@/services/api';

export default function VideoPage() {
  const { state, addGeneration } = useApp();
  const videoModels = useMemo(
    () =>
      state.models.filter((m) =>
        (m.modalities || []).some((mod) => mod.toLowerCase().includes('video')),
      ),
    [state.models],
  );
  const [prompt, setPrompt] = useState('A time-lapse of clouds over a mountain ridge');
  const [model, setModel] = useState(videoModels[0]?.id || 'video-compact');
  const [seconds, setSeconds] = useState(2);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<string | null>(null);

  const generate = useCallback(async () => {
    if (!prompt.trim()) return;
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      const res = await api.generateVideo(prompt, model, { seconds });
      const b64 = res?.data?.[0]?.b64_json;
      if (!b64) throw new Error('No video payload returned');
      const url = `data:video/mp4;base64,${b64}`;
      setResult(url);
      addGeneration({
        id: `vid-${Date.now()}`,
        type: 'video' as any,
        prompt,
        result: url,
        model,
        createdAt: new Date().toISOString(),
      } as any);
    } catch (e: any) {
      setError(e?.detail || e?.message || String(e));
    } finally {
      setBusy(false);
    }
  }, [prompt, model, seconds, addGeneration]);

  return (
    <div className="settings-page" style={{ padding: '24px 32px', maxWidth: 960, margin: '0 auto' }}>
      <div style={{ marginBottom: 20 }}>
        <h1 style={{ fontSize: 20, fontWeight: 500, margin: 0, color: 'var(--text-primary)' }}>
          Video generation
        </h1>
        <p style={{ fontSize: 13, color: 'var(--text-muted)', marginTop: 4 }}>
          Local text-to-video via pantry <code>/v1/video/generations</code>.
        </p>
      </div>

      <div style={{ display: 'grid', gap: 14 }}>
        <label style={{ display: 'grid', gap: 6 }}>
          <span style={{ fontSize: 12, color: 'var(--text-muted)' }}>Prompt</span>
          <textarea
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            rows={4}
            style={{
              width: '100%',
              resize: 'vertical',
              background: 'var(--bg-input)',
              border: '1px solid var(--border-card)',
              borderRadius: 10,
              padding: 12,
              color: 'var(--text-primary)',
              fontFamily: 'var(--font)',
            }}
          />
        </label>

        <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
          <label style={{ display: 'grid', gap: 6, minWidth: 220, flex: 1 }}>
            <span style={{ fontSize: 12, color: 'var(--text-muted)' }}>Model</span>
            <select
              value={model}
              onChange={(e) => setModel(e.target.value)}
              style={{
                background: 'var(--bg-input)',
                border: '1px solid var(--border-card)',
                borderRadius: 8,
                padding: '8px 10px',
                color: 'var(--text-primary)',
              }}
            >
              {(videoModels.length ? videoModels : [{ id: 'video-compact', label: 'video-compact' } as any]).map(
                (m) => (
                  <option key={m.id} value={m.id}>
                    {(m as any).label || m.id}
                  </option>
                ),
              )}
            </select>
          </label>
          <label style={{ display: 'grid', gap: 6, width: 140 }}>
            <span style={{ fontSize: 12, color: 'var(--text-muted)' }}>Seconds</span>
            <input
              type="number"
              min={1}
              max={8}
              value={seconds}
              onChange={(e) => setSeconds(Number(e.target.value) || 2)}
              style={{
                background: 'var(--bg-input)',
                border: '1px solid var(--border-card)',
                borderRadius: 8,
                padding: '8px 10px',
                color: 'var(--text-primary)',
              }}
            />
          </label>
        </div>

        <button className="gen-submit" onClick={generate} disabled={busy} style={{ width: 'fit-content' }}>
          {busy ? <FiLoader className="gen-spinner" /> : <FiPlay />}
          {busy ? 'Generating…' : 'Generate video'}
        </button>

        {error && (
          <div style={{ color: 'var(--accent-rose)', fontSize: 13 }}>
            {error}
            <button
              onClick={generate}
              style={{ marginLeft: 10, background: 'transparent', border: 'none', color: 'var(--accent-primary)', cursor: 'pointer' }}
            >
              <FiRefreshCw style={{ verticalAlign: 'middle' }} /> Retry
            </button>
          </div>
        )}

        {result && (
          <div style={{ marginTop: 8 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 8, color: 'var(--text-secondary)' }}>
              <FiFilm /> Preview
            </div>
            <video src={result} controls style={{ width: '100%', maxHeight: 420, borderRadius: 12, background: '#000' }} />
          </div>
        )}
      </div>
    </div>
  );
}
