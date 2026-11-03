import React, { useCallback, useEffect, useState } from 'react';
import { FiRefreshCw, FiShield } from 'react-icons/fi';
import api from '@/services/api';

export default function GovernancePage() {
  const [policy, setPolicy] = useState<any>(null);
  const [audit, setAudit] = useState<any>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [p, a] = await Promise.all([api.getPolicy(), api.getAudit(40)]);
      setPolicy(p);
      setAudit(a);
    } catch (e: any) {
      setError(e?.detail || e?.message || String(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  const deactivate = async () => {
    if (!confirm('Deactivate active policy and return to fail-open?')) return;
    try {
      await api.deactivatePolicy();
      await refresh();
    } catch (e: any) {
      alert(e?.detail || e?.message || String(e));
    }
  };

  const events = Array.isArray(audit?.events) ? [...audit.events].reverse() : [];

  return (
    <div className="settings-page" style={{ padding: '24px 32px', maxWidth: 1100, margin: '0 auto' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12, marginBottom: 20 }}>
        <div>
          <h1 style={{ fontSize: 20, fontWeight: 500, margin: 0, color: 'var(--text-primary)' }}>
            Governance & audit
          </h1>
          <p style={{ fontSize: 13, color: 'var(--text-muted)', marginTop: 4 }}>
            Signed allowlists and metadata-only audit (never prompts or completions).
          </p>
        </div>
        <div style={{ display: 'flex', gap: 8 }}>
          <button className="gen-submit" onClick={refresh} disabled={loading} style={{ width: 'auto' }}>
            <FiRefreshCw className={loading ? 'gen-spinner' : undefined} /> Refresh
          </button>
          {policy?.active && (
            <button className="gen-submit" onClick={deactivate} style={{ width: 'auto', background: 'var(--accent-rose)' }}>
              Deactivate policy
            </button>
          )}
        </div>
      </div>

      {error && <div style={{ color: 'var(--accent-rose)', marginBottom: 12 }}>{error}</div>}

      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 16, marginBottom: 18 }}>
        <div style={{ background: 'var(--bg-card)', border: '1px solid var(--border-card)', borderRadius: 12, padding: 16 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 10 }}>
            <FiShield /> <strong style={{ fontWeight: 500 }}>Policy</strong>
          </div>
          <div style={{ fontSize: 13, color: 'var(--text-secondary)', display: 'grid', gap: 6 }}>
            <div>State: {policy?.active ? 'Active' : policy?.reason || 'Inactive (fail-open)'}</div>
            <div>Issuer: {policy?.issuer || '—'}</div>
            <div>Allowlist: {policy?.package_count ?? 0}</div>
            <div>Session denies: {policy?.deny_count ?? 0}</div>
            <div style={{ wordBreak: 'break-all', fontFamily: 'var(--mono)', fontSize: 11 }}>
              {policy?.policy_path || '—'}
            </div>
          </div>
        </div>
        <div style={{ background: 'var(--bg-card)', border: '1px solid var(--border-card)', borderRadius: 12, padding: 16 }}>
          <div style={{ marginBottom: 10 }}><strong style={{ fontWeight: 500 }}>Audit log</strong></div>
          <div style={{ fontSize: 13, color: 'var(--text-secondary)', display: 'grid', gap: 6 }}>
            <div>Enabled: {String(audit?.enabled ?? '—')}</div>
            <div>SIEM: {audit?.siem || 'off'}</div>
            <div>Bytes: {audit?.bytes ?? 0}</div>
            <div style={{ wordBreak: 'break-all', fontFamily: 'var(--mono)', fontSize: 11 }}>
              {audit?.path || '—'}
            </div>
          </div>
        </div>
      </div>

      <div style={{ background: 'var(--bg-card)', border: '1px solid var(--border-card)', borderRadius: 12, overflow: 'hidden' }}>
        <div style={{ padding: '12px 14px', borderBottom: '1px solid var(--border-card)', fontWeight: 500 }}>
          Recent audit events
        </div>
        {!events.length ? (
          <div style={{ padding: 16, color: 'var(--text-muted)', fontSize: 13 }}>No events yet.</div>
        ) : (
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
            <thead>
              <tr style={{ textAlign: 'left', color: 'var(--text-muted)' }}>
                <th style={{ padding: '8px 12px' }}>When</th>
                <th style={{ padding: '8px 12px' }}>Action</th>
                <th style={{ padding: '8px 12px' }}>Model</th>
                <th style={{ padding: '8px 12px' }}>Policy</th>
                <th style={{ padding: '8px 12px' }}>Outcome</th>
                <th style={{ padding: '8px 12px' }}>Digest</th>
              </tr>
            </thead>
            <tbody>
              {events.map((e: any, i: number) => (
                <tr key={i} style={{ borderTop: '1px solid var(--border-subtle)' }}>
                  <td style={{ padding: '8px 12px', fontFamily: 'var(--mono)' }}>{(e.ts || '').replace('T', ' ').replace('Z', '')}</td>
                  <td style={{ padding: '8px 12px' }}>{e.action}</td>
                  <td style={{ padding: '8px 12px', fontFamily: 'var(--mono)' }}>{e.package_id || e.model || '—'}</td>
                  <td style={{ padding: '8px 12px' }}>{e.policy || '—'}</td>
                  <td style={{ padding: '8px 12px' }}>{e.outcome || '—'}</td>
                  <td style={{ padding: '8px 12px', fontFamily: 'var(--mono)' }}>
                    {(e.recipe_sha256 || '').slice(0, 12) || '—'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}
