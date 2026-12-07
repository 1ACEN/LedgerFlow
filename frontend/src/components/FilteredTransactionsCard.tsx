import React, { useEffect, useState } from 'react';
import { apiFetch, fmt_usd } from '../lib/api';
import { useCrossFilter } from '../lib/CrossFilterContext';
import { formatDimensionLabel } from '../lib/crossFilterUtils';

interface TransactionRecord {
  transaction_id: string;
  occurred_at: string | null;
  occurred_date: string | null;
  type: string;
  status: string;
  source: string;
  amount_usd: number;
  net_amount_usd: number;
  product_line: string | null;
  department: string | null;
  basis: string | null;
  provenance: string | null;
  description: string | null;
}

interface FilteredTransactionsCardProps {
  title?: string;
}

export const FilteredTransactionsCard: React.FC<FilteredTransactionsCardProps> = ({
  title = 'Contributing Underlying Transactions',
}) => {
  const { filters, toggleFilter } = useCrossFilter();
  const [rows, setRows] = useState<TransactionRecord[]>([]);
  const [totalMatching, setTotalMatching] = useState(0);
  const [loading, setLoading] = useState(false);

  const hasTxFilter = Boolean(
    filters.date || filters.month || filters.productLine || filters.department || filters.customerTier
  );

  useEffect(() => {
    if (!hasTxFilter) {
      setRows([]);
      setTotalMatching(0);
      return;
    }

    let cancelled = false;
    const params = new URLSearchParams({ limit: '25' });
    if (filters.date) params.set('date', filters.date);
    else if (filters.month) params.set('month', filters.month);
    if (filters.productLine) params.set('product_line', filters.productLine);
    if (filters.department) params.set('department', filters.department);
    if (filters.customerTier) params.set('customer_tier', filters.customerTier);

    setLoading(true);
    apiFetch(`/transactions/recent?${params.toString()}`)
      .then((res) => (res.ok ? res.json() : null))
      .then((payload) => {
        if (cancelled || !payload) return;
        setRows(payload.transactions || []);
        setTotalMatching(payload.total_matching ?? (payload.transactions?.length || 0));
      })
      .catch(() => {
        if (!cancelled) {
          setRows([]);
          setTotalMatching(0);
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [
    hasTxFilter,
    filters.date,
    filters.month,
    filters.productLine,
    filters.department,
    filters.customerTier,
  ]);

  if (!hasTxFilter) {
    return null;
  }

  return (
    <div className="card animate-in" style={{ marginTop: 4 }}>
      <div
        className="card-header"
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: 10,
        }}
      >
        <div>
          <span className="card-title">{title}</span>
          <span className="card-subtitle" style={{ display: 'block' }}>
            Live PostgreSQL ledger records matching active cross-filters
          </span>
        </div>
        <span
          className="badge-pill med"
          style={{ fontSize: 11, fontFamily: "'JetBrains Mono', monospace" }}
        >
          {loading
            ? 'Loading...'
            : `Showing ${rows.length} of ${totalMatching.toLocaleString()} matching`}
        </span>
      </div>

      <div className="card-body" style={{ padding: 0 }}>
        <div className="table-container" style={{ maxHeight: 340, overflowX: 'auto' }}>
          <table className="data-table" style={{ width: '100%', minWidth: 680 }}>
            <thead>
              <tr>
                <th style={{ minWidth: 105 }}>Date</th>
                <th>Description</th>
                <th>Type</th>
                <th>Product Line</th>
                <th>Basis</th>
                <th>Source</th>
                <th style={{ textAlign: 'right' }}>Gross USD</th>
                <th style={{ textAlign: 'right' }}>Net USD</th>
              </tr>
            </thead>
            <tbody>
              {loading ? (
                <tr>
                  <td colSpan={8} style={{ textAlign: 'center', padding: 24, color: 'var(--text-muted)' }}>
                    Fetching matching ledger entries from cloud database...
                  </td>
                </tr>
              ) : rows.length === 0 ? (
                <tr>
                  <td colSpan={8} className="empty-state">
                    <div className="empty-state-title">No underlying transactions match this filter combination</div>
                  </td>
                </tr>
              ) : (
                rows.map((tx) => {
                  const isNegative = (tx.net_amount_usd ?? 0) < 0;
                  return (
                    <tr key={tx.transaction_id}>
                      <td style={{ fontFamily: "'JetBrains Mono', monospace", fontSize: 11.5 }}>
                        {tx.occurred_date || (tx.occurred_at ? tx.occurred_at.slice(0, 10) : '—')}
                      </td>
                      <td style={{ maxWidth: 260 }}>
                        <div style={{ fontWeight: 600, color: 'var(--text-primary)', fontSize: 12 }}>
                          {tx.description || tx.transaction_id}
                        </div>
                        <div style={{ fontSize: 10.5, color: 'var(--text-muted)' }}>
                          {tx.provenance === 'simulated' ? 'Synthetic / Demo' : 'Observed'}
                          {tx.department ? ` · ${tx.department}` : ''}
                        </div>
                      </td>
                      <td>
                        <span className="badge-pill" style={{ fontSize: 10, textTransform: 'capitalize' }}>
                          {tx.type.replace(/_/g, ' ')}
                        </span>
                      </td>
                      <td>
                        {tx.product_line ? (
                          <button
                            type="button"
                            onClick={() => toggleFilter('productLine', tx.product_line!)}
                            style={{
                              background:
                                filters.productLine === tx.product_line
                                  ? 'var(--accent)'
                                  : 'var(--accent-soft)',
                              color:
                                filters.productLine === tx.product_line ? '#fff' : 'var(--accent)',
                              border: 'none',
                              borderRadius: 4,
                              padding: '2px 7px',
                              fontSize: 10.5,
                              fontWeight: 600,
                              cursor: 'pointer',
                            }}
                            title="Click to filter by this product line"
                          >
                            {formatDimensionLabel('productLine', tx.product_line)}
                          </button>
                        ) : (
                          <span style={{ color: 'var(--text-muted)', fontSize: 11 }}>—</span>
                        )}
                      </td>
                      <td style={{ fontSize: 11, textTransform: 'capitalize', color: 'var(--text-secondary)' }}>
                        {tx.basis || 'cash'}
                      </td>
                      <td style={{ fontSize: 11, textTransform: 'uppercase', color: 'var(--text-secondary)' }}>
                        {tx.source}
                      </td>
                      <td
                        style={{
                          textAlign: 'right',
                          fontFamily: "'JetBrains Mono', monospace",
                          fontWeight: 600,
                        }}
                      >
                        {fmt_usd(tx.amount_usd)}
                      </td>
                      <td
                        style={{
                          textAlign: 'right',
                          fontFamily: "'JetBrains Mono', monospace",
                          fontWeight: 700,
                          color: isNegative ? 'var(--red)' : 'var(--green)',
                        }}
                      >
                        {isNegative ? '' : '+'}
                        {fmt_usd(tx.net_amount_usd)}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
};

export default FilteredTransactionsCard;
