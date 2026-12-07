import { fmt_usd } from '../../lib/api';
import type { CashflowScenarios } from './useCashflow';
import { useCrossFilter } from '../../lib/CrossFilterContext';

interface ScenarioMatrixCardProps {
  scenarios: CashflowScenarios;
}

export const ScenarioMatrixCard = ({ scenarios }: ScenarioMatrixCardProps) => {
  const { filters, toggleFilter } = useCrossFilter();
  const worst = scenarios.worst_case;
  const base = scenarios.base_case;
  const best = scenarios.best_case;
  const activeScenario = filters.scenario;

  return (
    <div className="card animate-in stagger-4" style={{ height: '100%' }}>
      <div className="card-header" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 10 }}>
        <div>
          <span className="card-title">Cash Runway &amp; Scenario Sensitivity Projections</span>
          <span className="card-subtitle" style={{ display: 'block' }}>
            Machine learning quantile simulation: Best-Case (P90), Base-Case (P50), and Stress-Tested Worst-Case (P10) · Click a scenario to highlight forecast
          </span>
        </div>
        {activeScenario && (
          <button
            className="filter-reset-btn"
            onClick={() => toggleFilter('scenario', activeScenario)}
            style={{ fontSize: 10, padding: '2px 8px', borderRadius: 4 }}
          >
            Clear Scenario ✕
          </button>
        )}
      </div>

      <div className="card-body" style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 260px), 1fr))',
            gap: 16,
          }}
        >
          {/* Card 1: Worst-Case Scenario */}
          <div
            className="scenario-card worst"
            onClick={() => toggleFilter('scenario', 'p10')}
            role="button"
            tabIndex={0}
            onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') toggleFilter('scenario', 'p10'); }}
            style={{
              cursor: 'pointer',
              opacity: activeScenario && activeScenario !== 'p10' ? 0.42 : 1,
              outline: activeScenario === 'p10' ? '2px solid #fb7185' : 'none',
              transition: 'all 0.18s ease',
            }}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <span style={{ fontSize: 13, fontWeight: 700, color: '#fb7185' }}>
                Worst-Case (P10)
              </span>
              <span className="badge-pill low" style={{ fontSize: 10 }}>
                Stress Test
              </span>
            </div>

            <div>
              <div style={{ fontSize: 11, color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.4px' }}>
                Projected Runway Horizon
              </div>
              <div style={{ fontSize: 24, fontWeight: 800, color: '#f87171', fontFamily: "'JetBrains Mono', monospace", marginTop: 2 }}>
                {worst.runway_days >= 365 ? '365+ Days' : `${worst.runway_days} Days`}
              </div>
            </div>

            <div style={{ borderTop: '1px solid var(--border)', paddingTop: 10, display: 'flex', flexDirection: 'column', gap: 6, fontSize: 12 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span style={{ color: 'var(--text-muted)' }}>90D Ending Cash:</span>
                <span style={{ fontWeight: 600, color: 'var(--text-primary)', fontFamily: "'JetBrains Mono', monospace" }}>
                  {fmt_usd(worst.ending_cash_90d)}
                </span>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span style={{ color: 'var(--text-muted)' }}>90D Net Delta:</span>
                <span style={{ fontWeight: 600, color: worst.net_change_90d >= 0 ? 'var(--green)' : 'var(--red)', fontFamily: "'JetBrains Mono', monospace" }}>
                  {worst.net_change_90d >= 0 ? '+' : ''}{fmt_usd(worst.net_change_90d)}
                </span>
              </div>
            </div>

            <div style={{ fontSize: 11, color: 'var(--text-secondary)', lineHeight: 1.4, marginTop: 4 }}>
              Assumes collections slow by 20%, payment disputes rise, and cash burn peaks.
            </div>
          </div>

          {/* Card 2: Base-Case Scenario */}
          <div
            className="scenario-card base"
            onClick={() => toggleFilter('scenario', 'p50')}
            role="button"
            tabIndex={0}
            onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') toggleFilter('scenario', 'p50'); }}
            style={{
              cursor: 'pointer',
              opacity: activeScenario && activeScenario !== 'p50' ? 0.42 : 1,
              outline: activeScenario === 'p50' ? '2px solid #38bdf8' : 'none',
              transition: 'all 0.18s ease',
            }}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <span style={{ fontSize: 13, fontWeight: 700, color: '#60a5fa' }}>
                Base-Case (P50)
              </span>
              <span className="badge-pill med" style={{ fontSize: 10 }}>
                Expected Median
              </span>
            </div>

            <div>
              <div style={{ fontSize: 11, color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.4px' }}>
                Projected Runway Horizon
              </div>
              <div style={{ fontSize: 24, fontWeight: 800, color: '#38bdf8', fontFamily: "'JetBrains Mono', monospace", marginTop: 2 }}>
                {base.runway_days >= 365 ? '365+ Days' : `${base.runway_days} Days`}
              </div>
            </div>

            <div style={{ borderTop: '1px solid var(--border)', paddingTop: 10, display: 'flex', flexDirection: 'column', gap: 6, fontSize: 12 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span style={{ color: 'var(--text-muted)' }}>90D Ending Cash:</span>
                <span style={{ fontWeight: 600, color: 'var(--text-primary)', fontFamily: "'JetBrains Mono', monospace" }}>
                  {fmt_usd(base.ending_cash_90d)}
                </span>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span style={{ color: 'var(--text-muted)' }}>90D Net Delta:</span>
                <span style={{ fontWeight: 600, color: base.net_change_90d >= 0 ? 'var(--green)' : 'var(--red)', fontFamily: "'JetBrains Mono', monospace" }}>
                  {base.net_change_90d >= 0 ? '+' : ''}{fmt_usd(base.net_change_90d)}
                </span>
              </div>
            </div>

            <div style={{ fontSize: 11, color: 'var(--text-secondary)', lineHeight: 1.4, marginTop: 4 }}>
              Maintains current run rate of invoice realizations and steady operational cash inflows.
            </div>
          </div>

          {/* Card 3: Best-Case Scenario */}
          <div
            className="scenario-card best"
            onClick={() => toggleFilter('scenario', 'p90')}
            role="button"
            tabIndex={0}
            onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') toggleFilter('scenario', 'p90'); }}
            style={{
              cursor: 'pointer',
              opacity: activeScenario && activeScenario !== 'p90' ? 0.42 : 1,
              outline: activeScenario === 'p90' ? '2px solid #34d399' : 'none',
              transition: 'all 0.18s ease',
            }}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <span style={{ fontSize: 13, fontWeight: 700, color: '#34d399' }}>
                Best-Case (P90)
              </span>
              <span className="badge-pill high" style={{ fontSize: 10 }}>
                Optimistic Growth
              </span>
            </div>

            <div>
              <div style={{ fontSize: 11, color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.4px' }}>
                Projected Runway Horizon
              </div>
              <div style={{ fontSize: 24, fontWeight: 800, color: '#34d399', fontFamily: "'JetBrains Mono', monospace", marginTop: 2 }}>
                {best.runway_days >= 365 ? '365+ Days' : `${best.runway_days} Days`}
              </div>
            </div>

            <div style={{ borderTop: '1px solid var(--border)', paddingTop: 10, display: 'flex', flexDirection: 'column', gap: 6, fontSize: 12 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span style={{ color: 'var(--text-muted)' }}>90D Ending Cash:</span>
                <span style={{ fontWeight: 600, color: 'var(--text-primary)', fontFamily: "'JetBrains Mono', monospace" }}>
                  {fmt_usd(best.ending_cash_90d)}
                </span>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span style={{ color: 'var(--text-muted)' }}>90D Net Delta:</span>
                <span style={{ fontWeight: 600, color: 'var(--green)', fontFamily: "'JetBrains Mono', monospace" }}>
                  +{fmt_usd(best.net_change_90d)}
                </span>
              </div>
            </div>

            <div style={{ fontSize: 11, color: 'var(--text-secondary)', lineHeight: 1.4, marginTop: 4 }}>
              Accelerated invoice collections (+15%), low refund rate, and enhanced capital retention.
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
