import { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../../lib/api';

export interface ModelVersionInfo {
  model_name: string;
  version: string;
  stage: string;
  artifact_path: string;
  artifact_sha256: string;
  dataset_snapshot_id: string;
  feature_definition_version: string;
  git_revision: string;
  metrics: Record<string, unknown>;
  is_legacy: boolean;
  trained_at: string | null;
  promoted_at: string | null;
}

export interface PipelineRunInfo {
  run_id: string;
  model_name: string;
  stage: string;
  status: string;
  candidate_version: string | null;
  failure_reason: string | null;
  started_at: string | null;
  completed_at: string | null;
}

export interface DriftMonitoringInfo {
  report_id?: string;
  status: string;
  sample_size: number;
  psi_score: number | null;
  ks_stat: number | null;
  calibration_ece: number | null;
  scoring_age_hours: number | null;
  forecast_empirical_coverage?: number | null;
  data_freshness_hours?: number | null;
}

export interface IncidentInfo {
  incident_id: string;
  title: string;
  severity: string;
  state: string;
  owner: string | null;
  runbook: string | null;
  rail: string | null;
  mttd_seconds: number | null;
  mtta_seconds: number | null;
  mttr_seconds: number | null;
  hypotheses: Array<{
    hypothesis: string;
    confidence: string;
    supporting_observations: string[];
  }>;
  detected_at: string | null;
}

export interface MlPlatformState {
  versions: ModelVersionInfo[];
  runs: PipelineRunInfo[];
  monitoring: DriftMonitoringInfo | null;
  servingSummary: {
    total_requests: number;
    avg_latency_ms: number;
    fallback_count: number;
  };
  health: Record<string, { status: string; version?: string; error?: string }>;
  incidents: IncidentInfo[];
  economics: {
    eligible_volume_denominator_usd: number;
    break_even_conversion_loss_bps: number;
    projected_annualized_gross_savings_usd: number;
  } | null;
}

export function useMlPlatform(refreshKey?: number) {
  const [state, setState] = useState<MlPlatformState>({
    versions: [],
    runs: [],
    monitoring: null,
    servingSummary: { total_requests: 0, avg_latency_ms: 0, fallback_count: 0 },
    health: {},
    incidents: [],
    economics: null,
  });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<string | null>(null);

  const loadAll = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [modelsRes, healthRes, runsRes, monRes, incRes, econRes] = await Promise.all([
        apiFetch('/api/ml/models'),
        apiFetch('/api/ml/health'),
        apiFetch('/api/ml/pipeline/runs'),
        apiFetch('/api/ml/monitoring'),
        apiFetch('/api/aiops/incidents'),
        apiFetch('/api/ops/economics'),
      ]);

      const modelsJson = modelsRes.ok ? await modelsRes.json() : { versions: [] };
      const healthJson = healthRes.ok ? await healthRes.json() : { models: {} };
      const runsJson = runsRes.ok ? await runsRes.json() : { runs: [] };
      const monJson = monRes.ok ? await monRes.json() : {};
      const incJson = incRes.ok ? await incRes.json() : { incidents: [] };
      const econJson = econRes.ok ? await econRes.json() : null;

      setState({
        versions: modelsJson.versions || [],
        runs: runsJson.runs || [],
        monitoring: monJson.drift_monitoring || null,
        servingSummary: monJson.serving_summary || {
          total_requests: 0,
          avg_latency_ms: 0,
          fallback_count: 0,
        },
        health: healthJson.models || {},
        incidents: incJson.incidents || [],
        economics: econJson,
      });
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to load ML Platform telemetry');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadAll();
  }, [loadAll, refreshKey]);

  const rollbackModel = async (modelName: string) => {
    setActionMsg(null);
    const res = await apiFetch('/api/ml/models/rollback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model_name: modelName, reason: 'UI operator rollback' }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      setActionMsg(data.detail || 'Rollback failed');
      return;
    }
    setActionMsg(`Rolled back ${modelName} to ${data.restored_version}`);
    await loadAll();
  };

  const correlateIncidents = async () => {
    setActionMsg(null);
    const res = await apiFetch('/api/aiops/incidents/correlate', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    setActionMsg(
      data.opened_incident
        ? `Correlated incident opened: ${data.opened_incident.title}`
        : `Correlated ${data.hypotheses?.length || 0} signal hypotheses`
    );
    await loadAll();
  };

  const ackIncident = async (incidentId: string) => {
    await apiFetch(`/api/aiops/incidents/${incidentId}/acknowledge`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
    await loadAll();
  };

  const resolveIncident = async (incidentId: string) => {
    await apiFetch(`/api/aiops/incidents/${incidentId}/resolve`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ resolution_notes: 'Resolved via ML Platform console' }),
    });
    await loadAll();
  };

  return {
    state,
    loading,
    error,
    actionMsg,
    refetch: loadAll,
    rollbackModel,
    correlateIncidents,
    ackIncident,
    resolveIncident,
  };
}
