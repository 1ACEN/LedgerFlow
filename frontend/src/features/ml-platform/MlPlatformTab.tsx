import React from 'react';
import { fmt_usd } from '../../lib/api';
import { useAuth } from '../auth/AuthContext';
import { useMlPlatform } from './useMlPlatform';
import { ShadowOpsCard } from './ShadowOpsCard';

export const MlPlatformTab: React.FC<{ refreshKey?: number }> = ({ refreshKey }) => {
  const { user } = useAuth();
  const {
    state,
    loading,
    error,
    actionMsg,
    correlateIncidents,
    ackIncident,
    resolveIncident,
    rollbackModel,
  } = useMlPlatform(refreshKey);

  const isAdmin = user?.role.id === 'admin';

  if (loading && state.versions.length === 0) {
    return (
      <div className="card" style={{ padding: 24 }}>
        <div className="card-title">Loading ML Platform &amp; AIOps Diagnostics...</div>
      </div>
    );
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
      {error && (
        <div className="card" role="alert" style={{ padding: 14, borderColor: 'var(--red)' }}>
          <strong>ML Platform Error:</strong> {error}
        </div>
      )}
      {actionMsg && (
        <div className="card" role="status" style={{ padding: 12, borderColor: 'var(--accent)' }}>
          {actionMsg}
        </div>
      )}

      <ShadowOpsCard />

      {/* Serving Health & Drift Strip */}
      <div
        className="kpi-grid"
        style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(210px, 1fr))', gap: 16 }}
      >
        <div className="metric-card accent-blue" style={{ padding: '18px 20px' }}>
          <span className="metric-label">Registered Versions</span>
          <div className="metric-value">{state.versions.length}</div>
          <div className="metric-sub">
            {state.versions.filter((v) => v.stage === 'production').length} active in production
          </div>
        </div>

        <div className="metric-card accent-green" style={{ padding: '18px 20px' }}>
          <span className="metric-label" title="Population Stability Index and KS test on retry probabilities">
            Drift Monitor (PSI / KS)
          </span>
          <div className="metric-value">
            {state.monitoring?.psi_score != null ? state.monitoring.psi_score : '—'}
          </div>
          <div className="metric-sub">
            Status: {state.monitoring?.status || 'Unavailable'} · KS:{' '}
            {state.monitoring?.ks_stat != null ? state.monitoring.ks_stat : '—'}
          </div>
        </div>

        <div className="metric-card accent-purple" style={{ padding: '18px 20px' }}>
          <span className="metric-label">Online Serving Latency</span>
          <div className="metric-value">{state.servingSummary.avg_latency_ms} ms</div>
          <div className="metric-sub">
            {state.servingSummary.total_requests} calls · {state.servingSummary.fallback_count} fallbacks
          </div>
        </div>

        <div className="metric-card accent-yellow" style={{ padding: '18px 20px' }}>
          <span className="metric-label">Routing Opportunity (Annualized)</span>
          <div className="metric-value">
            {state.economics ? fmt_usd(state.economics.projected_annualized_gross_savings_usd) : '—'}
          </div>
          <div className="metric-sub">
            Break-even loss:{' '}
            {state.economics ? `${state.economics.break_even_conversion_loss_bps} bps` : '—'}
          </div>
        </div>
      </div>

      {/* Model Registry & Health */}
      <section className="card" aria-label="Model Registry and Lineage">
        <div className="card-header" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <div>
            <span className="card-title">Model Registry, Checksums &amp; Promotion Lineage</span>
            <span className="card-subtitle" style={{ display: 'block' }}>
              Immutable artifacts, SHA-256 verification, and single-production enforcement
            </span>
          </div>
        </div>
        <div className="card-body" style={{ padding: 0 }}>
          <div className="table-container">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Model</th>
                  <th>Version</th>
                  <th>Stage</th>
                  <th>Dataset / Feature Ver</th>
                  <th>SHA-256</th>
                  <th>Health</th>
                  {isAdmin && <th style={{ textAlign: 'right' }}>Admin</th>}
                </tr>
              </thead>
              <tbody>
                {state.versions.map((v) => {
                  const h = state.health[v.model_name];
                  return (
                    <tr key={`${v.model_name}-${v.version}`}>
                      <td style={{ fontWeight: 600 }}>{v.model_name}</td>
                      <td style={{ fontFamily: "'JetBrains Mono', monospace", fontSize: 12 }}>
                        {v.version}
                      </td>
                      <td>
                        <span className={`badge-pill ${v.stage === 'production' ? 'high' : 'med'}`}>
                          {v.stage}
                        </span>
                      </td>
                      <td style={{ fontSize: 12 }}>
                        {v.dataset_snapshot_id} · {v.feature_definition_version}
                      </td>
                      <td style={{ fontFamily: "'JetBrains Mono', monospace", fontSize: 11 }}>
                        {v.artifact_sha256.slice(0, 12)}...
                      </td>
                      <td>{v.stage === 'production' ? h?.status || 'checked' : '—'}</td>
                      {isAdmin && (
                        <td style={{ textAlign: 'right' }}>
                          {v.stage === 'production' && (
                            <button
                              type="button"
                              className="refresh-btn"
                              aria-label={`Rollback ${v.model_name}`}
                              onClick={() => rollbackModel(v.model_name)}
                            >
                              Rollback
                            </button>
                          )}
                        </td>
                      )}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      </section>

      {/* AIOps Incidents & Causal Hypotheses */}
      <section className="card" aria-label="AIOps Incidents and Hypotheses">
        <div
          className="card-header"
          style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12 }}
        >
          <div>
            <span className="card-title">AIOps Incidents &amp; Correlated Causal Hypotheses</span>
            <span className="card-subtitle" style={{ display: 'block' }}>
              Tracked lifecycle (open → acknowledged → resolved) with MTTD/MTTA/MTTR &amp; runbooks
            </span>
          </div>
          <button
            type="button"
            className="refresh-btn"
            aria-label="Correlate rail, ingestion, and ML signals"
            onClick={correlateIncidents}
          >
            Correlate Signals
          </button>
        </div>
        <div className="card-body" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          {state.incidents.length === 0 ? (
            <div className="empty-state">
              <div className="empty-state-title">No AIOps Incidents Recorded</div>
              <div className="empty-state-desc">
                Click &ldquo;Correlate Signals&rdquo; to evaluate rail SLOs, inbox quarantine, and drift alerts.
              </div>
            </div>
          ) : (
            state.incidents.map((inc) => (
              <div
                key={inc.incident_id}
                style={{
                  padding: 14,
                  background: 'var(--surface-subtle)',
                  border: '1px solid var(--border)',
                  borderRadius: 'var(--radius-sm)',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 8,
                }}
              >
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
                  <div>
                    <strong>{inc.title}</strong>{' '}
                    <span className={`badge-pill ${inc.state === 'resolved' ? 'high' : 'med'}`}>
                      {inc.state}
                    </span>
                  </div>
                  <div style={{ display: 'flex', gap: 8 }}>
                    {inc.state === 'open' && (
                      <button
                        type="button"
                        className="refresh-btn"
                        aria-label={`Acknowledge ${inc.incident_id}`}
                        onClick={() => ackIncident(inc.incident_id)}
                      >
                        Acknowledge
                      </button>
                    )}
                    {inc.state !== 'resolved' && (
                      <button
                        type="button"
                        className="refresh-btn"
                        aria-label={`Resolve ${inc.incident_id}`}
                        onClick={() => resolveIncident(inc.incident_id)}
                      >
                        Resolve
                      </button>
                    )}
                  </div>
                </div>
                <div style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                  Owner: {inc.owner || 'Unassigned'} · MTTD: {inc.mttd_seconds ?? '—'}s · MTTA:{' '}
                  {inc.mtta_seconds ?? '—'}s · MTTR: {inc.mttr_seconds ?? '—'}s
                </div>
                {inc.hypotheses.map((h, i) => (
                  <div key={i} style={{ fontSize: 12, color: 'var(--text-primary)' }}>
                    <strong>Hypothesis ({h.confidence}):</strong> {h.hypothesis}
                    <div style={{ color: 'var(--text-muted)' }}>
                      Observations: {h.supporting_observations.join(' | ')}
                    </div>
                  </div>
                ))}
              </div>
            ))
          )}
        </div>
      </section>

      {/* Pipeline Run History */}
      <section className="card" aria-label="ML Pipeline Run History">
        <div className="card-header">
          <span className="card-title">Pipeline Run History</span>
        </div>
        <div className="card-body" style={{ padding: 0 }}>
          <div className="table-container">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Run ID</th>
                  <th>Model</th>
                  <th>Stage</th>
                  <th>Status</th>
                  <th>Candidate</th>
                  <th>Notes</th>
                </tr>
              </thead>
              <tbody>
                {state.runs.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="empty-state">
                      No pipeline runs recorded yet.
                    </td>
                  </tr>
                ) : (
                  state.runs.map((r) => (
                    <tr key={r.run_id}>
                      <td style={{ fontFamily: "'JetBrains Mono', monospace", fontSize: 11 }}>{r.run_id}</td>
                      <td>{r.model_name}</td>
                      <td>{r.stage}</td>
                      <td>{r.status}</td>
                      <td style={{ fontFamily: "'JetBrains Mono', monospace", fontSize: 11 }}>
                        {r.candidate_version || '—'}
                      </td>
                      <td style={{ fontSize: 12 }}>{r.failure_reason || 'OK'}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      </section>
    </div>
  );
};
