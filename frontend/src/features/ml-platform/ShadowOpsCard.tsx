import React, { useEffect, useState } from 'react';
import { apiFetch } from '../../lib/api';

interface Benchmark { detected_incidents: number; total_incidents: number; false_alerts: number }
interface ShadowStatus {
  status: string; model_version: string; checked_at?: string; latest_bucket_at?: string;
  inference_ms?: number; recent_windows?: number; recent_anomalies?: number;
  input_provenance?: Record<string, number>;
  benchmark: Record<string, Benchmark>;
  predictions?: Array<{rail: string; bucket_ts: string; score: number; anomaly: boolean}>;
}

export const ShadowOpsCard: React.FC = () => {
  const [data, setData] = useState<ShadowStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const res = await apiFetch('/api/ml/shadow/ops');
        if (!res.ok) throw new Error(`Shadow status unavailable (${res.status})`);
        const value = await res.json();
        if (active) { setData(value); setError(null); }
      } catch (err) { if (active) setError(err instanceof Error ? err.message : 'Shadow status unavailable'); }
    };
    void load();
    const timer = window.setInterval(load, 60000);
    return () => { active = false; window.clearInterval(timer); };
  }, []);
  return <section className="card" aria-label="Experimental deep learning shadow model">
    <div className="card-header"><span className="card-title">Deep Learning ? LSTM Shadow Monitor</span></div>
    <div className="card-body" style={{padding: 20}}>
      <p><strong>Experimental ? validated on simulated data.</strong> Runs alongside the existing ML detector. No payment actions or operational alerts are triggered by this model.</p>
      {error && <p role="alert">{error}. Previously displayed results may be stale.</p>}
      {!data && !error && <p>Loading shadow model status?</p>}
      {data && <>
        <p><strong>Status:</strong> {data.status.replace(/_/g, ' ')} ? <strong>Version:</strong> {data.model_version}</p>
        <p>Recent windows: {data.recent_windows ?? '?'} ? Flagged windows: {data.recent_anomalies ?? '?'} ? Batch scoring latency: {data.inference_ms != null ? `${data.inference_ms} ms` : '?'}</p>
        <p>Latest input bucket: {data.latest_bucket_at ? new Date(data.latest_bucket_at).toLocaleString() : 'No eligible recent telemetry'}<br/>Worker checked: {data.checked_at ? new Date(data.checked_at).toLocaleString() : 'Not yet reported'}</p>
        <p>Input records by provenance: {Object.entries(data.input_provenance || {}).map(([k,v]) => `${k}: ${v}`).join(' ? ') || 'None'}. Requires eight 15-minute buckets of supported authorization telemetry with gateway latency.</p>
        <h3>Historical simulation benchmark</h3>
        <p>Four injected incidents; these are test results, not current incidents or verified business impact.</p>
        <table className="data-table"><thead><tr><th>Detector</th><th>Incidents detected</th><th>False alerts</th></tr></thead>
          <tbody>{[['lstm_autoencoder_clean', 'LSTM autoencoder'], ['isolation_forest', 'Isolation Forest']].map(([key,label]) => {
            const m = data.benchmark[key];
            return m ? <tr key={key}><td>{label}</td><td>{m.detected_incidents}/{m.total_incidents}</td><td>{m.false_alerts}</td></tr> : null;
          })}</tbody>
        </table>
        <p>The LSTM detected one more simulated incident but produced twice as many false alerts. It remains in shadow mode.</p>
      </>}
    </div>
  </section>;
};
