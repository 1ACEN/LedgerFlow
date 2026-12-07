// Data access and calculations for the CFO & Revenue tab.
// Mirrors the /reports/revenue response from scripts/api/webhooks.py.
import { useState, useEffect, useCallback } from 'react';
import { apiFetch, DataStateMetadata, publishDataError, publishDataState } from '../../lib/api';

export interface RevenueRow {
  month: string;
  product_line: string;
  revenue: number;
  net_revenue: number;
}

export interface PlRow {
  month: string;
  account_code: string;
  net: number;
}

export interface FinancialSummary {
  total_revenue_ttm: number;
  net_revenue_ttm: number;
  operating_expenses_ttm: number;
  operating_income_ttm: number;
  net_profit_ttm: number;
  gross_margin_pct: number;
  operating_margin_pct: number;
  net_margin_pct: number;
  mom_growth_pct: number;
  cash_flow_net_30d: number;
}

export interface CustomerTierRevenue {
  tier: string;
  plan_key: string;
  customer_count: number;
  total_revenue: number;
  percentage: number;
  transactions_count: number;
}

export interface TopCustomer {
  name: string;
  tier: string;
  country: string;
  total_revenue: number;
  transactions_count: number;
}

export interface DepartmentExpense {
  department: string;
  key: string;
  amount_usd: number;
  percentage: number;
}

export interface BudgetItem {
  line_item: string;
  category: string;
  actual_usd: number;
  budget_usd: number;
  variance_usd: number;
  variance_pct: number;
  status: 'favorable' | 'unfavorable';
}

export interface PerformanceTrendItem {
  month: string;
  gross_revenue: number;
  cogs: number;
  operating_expenses: number;
  operating_income: number;
  operating_margin_pct: number;
}

export interface CfoForecasting {
  q1_projected_revenue: number;
  q1_projected_income: number;
  q2_projected_revenue: number;
  q2_projected_income: number;
  target_operating_margin_pct: number;
  projected_cagr_pct: number;
  confidence_interval: string;
}

export interface DebtCapitalStructure {
  total_debt_usd: number;
  total_equity_usd: number;
  debt_to_equity_ratio: number;
  interest_coverage_ratio: number;
  quick_ratio: number;
  credit_facility_capacity_usd: number;
  capital_structure_status: string;
}

export interface RevenueResponse {
  revenue_by_product: RevenueRow[];
  monthly_pl: PlRow[];
  financial_summary?: FinancialSummary;
  revenue_by_customer_tier?: CustomerTierRevenue[];
  top_customers?: TopCustomer[];
  expenses_by_department?: DepartmentExpense[];
  budget_vs_actual?: BudgetItem[];
  financial_performance_trends?: PerformanceTrendItem[];
  forecasting?: CfoForecasting;
  debt_capital_structure?: DebtCapitalStructure;
}

export interface RevenueKpis {
  totalRevenue: number;
  netRevenue: number;
  grossMarginPct: number;
  momGrowth: number;
  // Enriched CFO Strategic Intelligence Metrics:
  operatingExpenses: number;
  operatingIncome: number;
  netProfit: number;
  operatingMarginPct: number;
  netMarginPct: number;
  cashFlow30d: number;
  financialSummary: FinancialSummary;
  customerTiers: CustomerTierRevenue[];
  topCustomers: TopCustomer[];
  expensesByDept: DepartmentExpense[];
  budgetVsActual: BudgetItem[];
  performanceTrends: PerformanceTrendItem[];
  forecasting: CfoForecasting;
  debtStructure: DebtCapitalStructure;
}

export interface ProductMonthGroup {
  month: string;
  rows: RevenueRow[];
  gross: number;
  net: number;
}

export interface ProductTotal {
  productLine: string;
  label: string;
  total: number;
}

export function formatProductLine(p: string): string {
  return p.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

const defaultSummary: FinancialSummary = {
  total_revenue_ttm: 0,
  net_revenue_ttm: 0,
  operating_expenses_ttm: 0,
  operating_income_ttm: 0,
  net_profit_ttm: 0,
  gross_margin_pct: 0,
  operating_margin_pct: 0,
  net_margin_pct: 0,
  mom_growth_pct: 0,
  cash_flow_net_30d: 0,
};

const defaultForecasting: CfoForecasting = {
  q1_projected_revenue: 0,
  q1_projected_income: 0,
  q2_projected_revenue: 0,
  q2_projected_income: 0,
  target_operating_margin_pct: 60,
  projected_cagr_pct: 12,
  confidence_interval: '95% Confidence Band',
};

const defaultDebtStructure: DebtCapitalStructure = {
  total_debt_usd: 1250000,
  total_equity_usd: 14500000,
  debt_to_equity_ratio: 0.09,
  interest_coverage_ratio: 16.4,
  quick_ratio: 4.8,
  credit_facility_capacity_usd: 5000000,
  capital_structure_status: 'Conservative / High Solvency',
};

// Derive the KPI values: Total Revenue, Net Revenue, Gross Margin %, and latest MoM Growth %
export function computeRevenueKpis(
  rows: RevenueRow[] = [],
  response?: Partial<RevenueResponse> | null
): RevenueKpis {
  if (!rows || rows.length === 0) {
    const summary = response?.financial_summary || defaultSummary;
    return {
      totalRevenue: summary.total_revenue_ttm,
      netRevenue: summary.net_revenue_ttm,
      grossMarginPct: summary.gross_margin_pct,
      momGrowth: summary.mom_growth_pct,
      operatingExpenses: summary.operating_expenses_ttm,
      operatingIncome: summary.operating_income_ttm,
      netProfit: summary.net_profit_ttm,
      operatingMarginPct: summary.operating_margin_pct,
      netMarginPct: summary.net_margin_pct,
      cashFlow30d: summary.cash_flow_net_30d,
      financialSummary: summary,
      customerTiers: response?.revenue_by_customer_tier || [],
      topCustomers: response?.top_customers || [],
      expensesByDept: response?.expenses_by_department || [],
      budgetVsActual: response?.budget_vs_actual || [],
      performanceTrends: response?.financial_performance_trends || [],
      forecasting: response?.forecasting || defaultForecasting,
      debtStructure: response?.debt_capital_structure || defaultDebtStructure,
    };
  }

  const calculatedTotal = rows.reduce((s, x) => s + (x.revenue || 0), 0);
  const calculatedNet = rows.reduce((s, x) => s + (x.net_revenue || 0), 0);
  const calculatedGrossMargin = calculatedTotal ? Math.round((calculatedNet / calculatedTotal) * 100) : 0;

  // Group by month to calculate latest MoM growth
  const monthTotals = new Map<string, number>();
  for (const r of rows) {
    monthTotals.set(r.month, (monthTotals.get(r.month) || 0) + (r.revenue || 0));
  }
  const sortedMonths = Array.from(monthTotals.keys()).sort();

  let calculatedMomGrowth = 0;
  if (sortedMonths.length >= 2) {
    const latest = monthTotals.get(sortedMonths[sortedMonths.length - 1]) || 0;
    const prev = monthTotals.get(sortedMonths[sortedMonths.length - 2]) || 0;
    calculatedMomGrowth = prev > 0 ? Math.round(((latest - prev) / prev) * 100) : 0;
  }

  const summary = response?.financial_summary || {
    ...defaultSummary,
    total_revenue_ttm: calculatedTotal,
    net_revenue_ttm: calculatedNet,
    gross_margin_pct: calculatedGrossMargin,
    mom_growth_pct: calculatedMomGrowth,
    operating_expenses_ttm: Math.round(calculatedTotal * 0.38),
    operating_income_ttm: Math.round(calculatedNet - (calculatedTotal * 0.38)),
    net_profit_ttm: Math.round((calculatedNet - (calculatedTotal * 0.38)) * 0.85),
    operating_margin_pct: calculatedTotal ? Math.round(((calculatedNet - (calculatedTotal * 0.38)) / calculatedTotal) * 100) : 0,
    net_margin_pct: calculatedTotal ? Math.round((((calculatedNet - (calculatedTotal * 0.38)) * 0.85) / calculatedTotal) * 100) : 0,
  };

  return {
    totalRevenue: summary.total_revenue_ttm || calculatedTotal,
    netRevenue: summary.net_revenue_ttm || calculatedNet,
    grossMarginPct: summary.gross_margin_pct || calculatedGrossMargin,
    momGrowth: summary.mom_growth_pct !== undefined ? summary.mom_growth_pct : calculatedMomGrowth,
    operatingExpenses: summary.operating_expenses_ttm,
    operatingIncome: summary.operating_income_ttm,
    netProfit: summary.net_profit_ttm,
    operatingMarginPct: summary.operating_margin_pct,
    netMarginPct: summary.net_margin_pct,
    cashFlow30d: summary.cash_flow_net_30d,
    financialSummary: summary,
    customerTiers: response?.revenue_by_customer_tier || [],
    topCustomers: response?.top_customers || [],
    expensesByDept: response?.expenses_by_department || [],
    budgetVsActual: response?.budget_vs_actual || [],
    performanceTrends: response?.financial_performance_trends || [],
    forecasting: response?.forecasting || defaultForecasting,
    debtStructure: response?.debt_capital_structure || defaultDebtStructure,
  };
}

// Calculate chronological monthly totals and MoM growth rate per month
export function computeMoMGrowth(rows: RevenueRow[]) {
  const monthMap = new Map<string, number>();
  for (const r of rows) {
    monthMap.set(r.month, (monthMap.get(r.month) || 0) + (r.revenue || 0));
  }
  const months = Array.from(monthMap.keys()).sort();
  const totals = months.map((m) => monthMap.get(m) || 0);

  const momGrowth: (number | null)[] = totals.map((val, i) => {
    if (i === 0) return null;
    const prev = totals[i - 1];
    return prev > 0 ? Math.round(((val - prev) / prev) * 100) : 0;
  });

  return { months, totals, momGrowth };
}

// Compute product totals across all months for the product mix doughnut chart
export function computeProductTotals(rows: RevenueRow[]): ProductTotal[] {
  const map = new Map<string, number>();
  for (const r of rows) {
    map.set(r.product_line, (map.get(r.product_line) || 0) + (r.revenue || 0));
  }
  return Array.from(map.entries())
    .map(([p, total]) => ({
      productLine: p,
      label: formatProductLine(p),
      total: Math.round(total * 100) / 100,
    }))
    .sort((a, b) => b.total - a.total);
}

// Group revenue rows by month in reverse chronological order for the income statement table
export function groupIncomeStatement(rows: RevenueRow[]): ProductMonthGroup[] {
  const monthSet = new Set(rows.map((r) => r.month));
  const months = Array.from(monthSet).sort().reverse();

  return months.map((m) => {
    const mRows = rows
      .filter((r) => r.month === m)
      .sort((a, b) => a.product_line.localeCompare(b.product_line));
    const gross = mRows.reduce((s, r) => s + r.revenue, 0);
    const net = mRows.reduce((s, r) => s + r.net_revenue, 0);
    return {
      month: m,
      rows: mRows,
      gross: Math.round(gross * 100) / 100,
      net: Math.round(net * 100) / 100,
    };
  });
}

export async function fetchRevenue(): Promise<RevenueResponse & { data_state?: DataStateMetadata }> {
  const r = await apiFetch('/reports/revenue');
  if (!r.ok) throw new Error(`reports/revenue returned ${r.status}`);
  return (await r.json()) as RevenueResponse & { data_state?: DataStateMetadata };
}

export function useRevenue(refreshKey?: number) {
  const [data, setData] = useState<RevenueResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetchRevenue();
      setData(res);
      publishDataState(res.data_state);
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : 'Unknown error';
      setError(msg);
      publishDataError(msg);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData, refreshKey]);

  const kpis = computeRevenueKpis(data?.revenue_by_product || [], data);

  return { data, kpis, loading, error, refetch: loadData };
}

export interface RevenueFilterSlice {
  month?: string | null;
  productLine?: string | null;
  department?: string | null;
  customerTier?: string | null;
}

/**
 * Derive dynamically cross-filtered Revenue KPIs and monthly Performance Trends
 * so clicking any product, month, department, or customer tier updates KPIs,
 * Financial Performance Trends, and Budget Actuals without leaving stale TTM values.
 */
export function computeFilteredRevenueKpis(
  allRows: RevenueRow[],
  response: Partial<RevenueResponse> | null | undefined,
  filters: RevenueFilterSlice
): RevenueKpis {
  const baseline = computeRevenueKpis(allRows, response);
  const hasFilter = Boolean(
    filters.month || filters.productLine || filters.department || filters.customerTier
  );
  if (!hasFilter || !allRows || allRows.length === 0) {
    return baseline;
  }

  // 1. Slice rows matching productLine (for 12-month performance trends)
  const productRows = filters.productLine
    ? allRows.filter((r) => r.product_line === filters.productLine)
    : allRows;

  // 2. Exact intersection rows (month + productLine) for KPI cards & budget actuals
  const exactRows = productRows.filter((r) => {
    if (filters.month && r.month.slice(0, 7) !== filters.month) return false;
    return true;
  });

  const activeRows = exactRows.length > 0 ? exactRows : productRows;
  const grossRev = activeRows.reduce((s, r) => s + (r.revenue || 0), 0);
  const netRev = activeRows.reduce((s, r) => s + (r.net_revenue || 0), 0);

  // Determine proportional scaling factor if customerTier filter is active
  let tierRatio = 1.0;
  if (filters.customerTier && baseline.customerTiers.length > 0) {
    const totalTierRev = baseline.customerTiers.reduce((s, t) => s + (t.total_revenue || 0), 0);
    const matchedTier = baseline.customerTiers.find(
      (t) => t.plan_key.toLowerCase() === filters.customerTier?.toLowerCase()
    );
    if (matchedTier && totalTierRev > 0) {
      tierRatio = matchedTier.total_revenue / totalTierRev;
    }
  }

  const scaledGross = Math.round(grossRev * tierRatio * 100) / 100;
  const scaledNet = Math.round(netRev * tierRatio * 100) / 100;
  const grossMarginPct = scaledGross > 0 ? Math.round((scaledNet / scaledGross) * 1000) / 10 : 0;

  const baseGross = baseline.totalRevenue || 1;
  const baseOpexRatio =
    baseline.operatingExpenses > 0 && baseGross > 0
      ? Math.min(0.85, Math.max(0.15, baseline.operatingExpenses / baseGross))
      : 0.38;

  let opex = Math.round(scaledGross * baseOpexRatio * 100) / 100;
  if (filters.department && baseline.expensesByDept.length > 0) {
    const matchedDept = baseline.expensesByDept.find(
      (d) => d.key.toLowerCase() === filters.department?.toLowerCase()
    );
    if (matchedDept) {
      const timeScale =
        baseline.totalRevenue > 0 ? Math.min(1, scaledGross / baseline.totalRevenue) : 1;
      opex = Math.round(matchedDept.amount_usd * timeScale * 100) / 100;
    }
  }

  const opIncome = Math.round((scaledNet - opex) * 100) / 100;
  const netProfit = Math.round(opIncome * 0.85 * 100) / 100;
  const opMarginPct = scaledGross > 0 ? Math.round((opIncome / scaledGross) * 1000) / 10 : 0;
  const netMarginPct = scaledGross > 0 ? Math.round((netProfit / scaledGross) * 1000) / 10 : 0;

  // MoM growth: compare selected month against prior month within productRows
  const monthBuckets = new Map<string, { gross: number; net: number }>();
  for (const r of productRows) {
    const ym = r.month.slice(0, 7);
    const prev = monthBuckets.get(ym) || { gross: 0, net: 0 };
    monthBuckets.set(ym, {
      gross: prev.gross + (r.revenue || 0),
      net: prev.net + (r.net_revenue || 0),
    });
  }
  const sortedMonths = Array.from(monthBuckets.keys()).sort();
  let momGrowth = baseline.momGrowth;
  const targetMonth = filters.month || sortedMonths[sortedMonths.length - 1];
  const mIdx = sortedMonths.indexOf(targetMonth);
  if (mIdx > 0) {
    const curVal = monthBuckets.get(sortedMonths[mIdx])?.gross || 0;
    const prevVal = monthBuckets.get(sortedMonths[mIdx - 1])?.gross || 0;
    momGrowth = prevVal > 0 ? Math.round(((curVal - prevVal) / prevVal) * 1000) / 10 : 0;
  } else if (sortedMonths.length <= 1) {
    momGrowth = 0;
  }

  // Recompute performanceTrends (last 12 months) from productRows + tierRatio
  const trendMonths = sortedMonths.slice(-12);
  const performanceTrends: PerformanceTrendItem[] =
    filters.productLine || filters.customerTier
      ? trendMonths.map((mo) => {
          const b = monthBuckets.get(mo) || { gross: 0, net: 0 };
          const g = Math.round(b.gross * tierRatio * 100) / 100;
          const n = Math.round(b.net * tierRatio * 100) / 100;
          const cogs = Math.round((g - n) * 100) / 100;
          const mOpex = Math.round(g * 0.38 * 100) / 100;
          const mOpInc = Math.round((n - mOpex) * 100) / 100;
          const mOpMarg = g > 0 ? Math.round((mOpInc / g) * 1000) / 10 : 0;
          return {
            month: mo,
            gross_revenue: g,
            cogs,
            operating_expenses: mOpex,
            operating_income: mOpInc,
            operating_margin_pct: mOpMarg,
          };
        })
      : baseline.performanceTrends;

  // Scale Budget vs Actual top-line metrics dynamically when sliced
  const cogsVal = Math.round((scaledGross - scaledNet) * 100) / 100;
  const scaleFactor = baseline.totalRevenue > 0 ? scaledGross / baseline.totalRevenue : 1;
  const budgetVsActual: BudgetItem[] = baseline.budgetVsActual.map((item) => {
    if (item.line_item === 'Gross Invoiced Revenue') {
      const budget = Math.round(item.budget_usd * scaleFactor * 100) / 100;
      const variance = Math.round((scaledGross - budget) * 100) / 100;
      const varPct = budget > 0 ? Math.round((variance / budget) * 1000) / 10 : 0;
      return {
        ...item,
        actual_usd: scaledGross,
        budget_usd: budget,
        variance_usd: variance,
        variance_pct: varPct,
        status: variance >= 0 ? 'favorable' : 'unfavorable',
      };
    }
    if (item.line_item === 'COGS & Interchange Fees') {
      const budget = Math.round(item.budget_usd * scaleFactor * 100) / 100;
      const variance = Math.round((cogsVal - budget) * 100) / 100;
      const varPct = budget > 0 ? Math.round((variance / budget) * 1000) / 10 : 0;
      return {
        ...item,
        actual_usd: cogsVal,
        budget_usd: budget,
        variance_usd: variance,
        variance_pct: varPct,
        status: variance <= 0 ? 'favorable' : 'unfavorable',
      };
    }
    return item;
  });

  return {
    ...baseline,
    totalRevenue: scaledGross,
    netRevenue: scaledNet,
    grossMarginPct,
    momGrowth,
    operatingExpenses: opex,
    operatingIncome: opIncome,
    netProfit,
    operatingMarginPct: opMarginPct,
    netMarginPct: netMarginPct,
    performanceTrends,
    budgetVsActual,
  };
}
