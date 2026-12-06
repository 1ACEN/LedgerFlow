#!/usr/bin/env python3
"""
LedgerFlow: Database Migration Runner (PostgreSQL)

Applies schema migrations on deployment (Fly.io / Render release command).
Tracks applied migrations in a version table.

Usage:
    python scripts/db/migrate.py
    python scripts/db/migrate.py --db-url postgresql://ledgerflow:ledgerflow@localhost:5433/ledgerflow
"""

from __future__ import annotations

import argparse
from typing import Any

from rich.console import Console

from scripts.db.connection import normalize_database_url, open_direct_conn

console = Console()

MIGRATIONS = [
    # Each migration: (version, description, sql)
    (
        "001",
        "Create core schema",
        """
        CREATE SCHEMA IF NOT EXISTS analytics;
        CREATE SCHEMA IF NOT EXISTS ml;

        CREATE TABLE IF NOT EXISTS transactions (
            transaction_id      VARCHAR PRIMARY KEY,
            idempotency_key     VARCHAR UNIQUE,
            occurred_at         TIMESTAMP WITH TIME ZONE NOT NULL,
            posted_at           TIMESTAMP WITH TIME ZONE,
            occurred_date       DATE,
            posted_date         DATE,
            occurred_hour       SMALLINT,
            occurred_dow        SMALLINT,
            occurred_week       SMALLINT,
            occurred_month      SMALLINT,
            occurred_quarter    SMALLINT,
            occurred_year       SMALLINT,
            type                VARCHAR NOT NULL,
            status              VARCHAR NOT NULL,
            source              VARCHAR NOT NULL,
            amount              BIGINT NOT NULL,
            currency            CHAR(3) NOT NULL,
            fx_rate             DOUBLE PRECISION NOT NULL DEFAULT 1.0,
            net_amount          BIGINT NOT NULL,
            fee_amount          BIGINT NOT NULL DEFAULT 0,
            customer_id         VARCHAR,
            merchant_account_id VARCHAR,
            product_line        VARCHAR,
            department          VARCHAR,
            account_code        VARCHAR,
            cost_center         VARCHAR,
            basis               VARCHAR NOT NULL DEFAULT 'cash',
            decline_code        VARCHAR,
            risk_level          VARCHAR DEFAULT 'normal',
            dispute_id          VARCHAR,
            dispute_status      VARCHAR,
            is_recurring        BOOLEAN DEFAULT FALSE,
            description         VARCHAR,
            metadata_json       JSONB,
            ingested_at         TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            batch_id            VARCHAR,
            amount_usd          DOUBLE PRECISION GENERATED ALWAYS AS (amount * fx_rate / 100.0) STORED,
            net_amount_usd      DOUBLE PRECISION GENERATED ALWAYS AS (net_amount * fx_rate / 100.0) STORED,
            fee_amount_usd      DOUBLE PRECISION GENERATED ALWAYS AS (fee_amount * fx_rate / 100.0) STORED
        );

        CREATE TABLE IF NOT EXISTS customers (
            customer_id     VARCHAR PRIMARY KEY,
            customer_email  VARCHAR,
            customer_name   VARCHAR,
            created_at      TIMESTAMP WITH TIME ZONE,
            country         CHAR(2),
            plan            VARCHAR,
            ltv_usd         DOUBLE PRECISION DEFAULT 0,
            is_active       BOOLEAN DEFAULT TRUE
        );

        CREATE TABLE IF NOT EXISTS merchants (
            merchant_account_id VARCHAR PRIMARY KEY,
            account_name        VARCHAR,
            currency            CHAR(3),
            country             CHAR(2),
            is_active           BOOLEAN DEFAULT TRUE
        );
    """,
    ),
    (
        "002",
        "Create ML tables",
        """
        CREATE TABLE IF NOT EXISTS ml.cash_flow_forecast (
            forecast_date           DATE NOT NULL,
            prediction_date         DATE NOT NULL,
            horizon_days            SMALLINT NOT NULL,
            p10_net_flow_usd        DOUBLE PRECISION,
            p50_net_flow_usd        DOUBLE PRECISION,
            p90_net_flow_usd        DOUBLE PRECISION,
            p50_inflows_usd         DOUBLE PRECISION,
            p50_outflows_usd        DOUBLE PRECISION,
            starting_cash_usd       DOUBLE PRECISION,
            p10_cumulative_cash_usd DOUBLE PRECISION,
            p50_cumulative_cash_usd DOUBLE PRECISION,
            p90_cumulative_cash_usd DOUBLE PRECISION,
            p10_runway_days         SMALLINT,
            p50_runway_days         SMALLINT,
            p90_runway_days         SMALLINT,
            model_version           VARCHAR,
            model_trained_at        TIMESTAMP WITH TIME ZONE,
            feature_set_version     VARCHAR,
            created_at              TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            PRIMARY KEY (forecast_date, prediction_date)
        );

        CREATE TABLE IF NOT EXISTS ml.decline_predictions (
            transaction_id              VARCHAR PRIMARY KEY,
            decline_code                VARCHAR,
            card_brand                  VARCHAR,
            card_funding                VARCHAR,
            amount_usd                  DOUBLE PRECISION,
            occurred_hour               SMALLINT,
            customer_id                 VARCHAR,
            customer_retry_history      JSONB,
            retry_success_probability   DOUBLE PRECISION,
            recommended_action          VARCHAR,
            recommended_retry_at        TIMESTAMP WITH TIME ZONE,
            expected_recovery_usd       DOUBLE PRECISION,
            model_version               VARCHAR,
            scored_at                   TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS ml.model_registry (
            model_name          VARCHAR PRIMARY KEY,
            version             VARCHAR NOT NULL,
            file_path           VARCHAR NOT NULL,
            metrics_json        JSONB,
            trained_at          TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            is_active           BOOLEAN DEFAULT TRUE,
            feature_columns     VARCHAR[],
            target_column       VARCHAR
        );
    """,
    ),
    (
        "003",
        "Create analytics views",
        """
        CREATE OR REPLACE VIEW analytics.daily_cash_position AS
        SELECT
            posted_date AS date,
            SUM(CASE WHEN net_amount_usd > 0 THEN net_amount_usd ELSE 0 END) AS inflows_usd,
            SUM(CASE WHEN net_amount_usd < 0 THEN -net_amount_usd ELSE 0 END) AS outflows_usd,
            SUM(net_amount_usd) AS net_flow_usd,
            SUM(SUM(net_amount_usd)) OVER (ORDER BY posted_date ROWS UNBOUNDED PRECEDING) AS cumulative_cash_usd
        FROM transactions
        WHERE basis = 'cash' AND status = 'succeeded'
        GROUP BY posted_date
        ORDER BY posted_date;

        CREATE OR REPLACE VIEW analytics.monthly_pl AS
        SELECT
            DATE_TRUNC('month', occurred_at)::DATE AS month,
            account_code,
            SUM(CASE WHEN net_amount_usd > 0 THEN net_amount_usd ELSE 0 END) AS credit_usd,
            SUM(CASE WHEN net_amount_usd < 0 THEN -net_amount_usd ELSE 0 END) AS debit_usd,
            SUM(net_amount_usd) AS net_usd
        FROM transactions
        WHERE basis = 'accrual' AND status = 'succeeded'
        GROUP BY DATE_TRUNC('month', occurred_at), account_code
        ORDER BY month, account_code;

        CREATE OR REPLACE VIEW analytics.revenue_by_product AS
        SELECT
            DATE_TRUNC('month', occurred_at)::DATE AS month,
            product_line,
            SUM(amount_usd) FILTER (WHERE type IN ('charge', 'invoice_payment') AND status = 'succeeded') AS revenue_usd,
            SUM(amount_usd) FILTER (WHERE type = 'refund' AND status = 'succeeded') AS refunds_usd,
            SUM(amount_usd) FILTER (WHERE type IN ('charge', 'invoice_payment') AND status = 'succeeded') -
            COALESCE(SUM(amount_usd) FILTER (WHERE type = 'refund' AND status = 'succeeded'), 0) AS net_revenue_usd
        FROM transactions
        WHERE basis = 'accrual' AND product_line IS NOT NULL
        GROUP BY DATE_TRUNC('month', occurred_at), product_line
        ORDER BY month, product_line;

        CREATE OR REPLACE VIEW analytics.success_rate_daily AS
        SELECT
            occurred_date,
            source,
            COUNT(*) AS total_transactions,
            COUNT(*) FILTER (WHERE status = 'succeeded') AS succeeded_count,
            COUNT(*) FILTER (WHERE status = 'succeeded') * 1.0 / COUNT(*) AS success_rate
        FROM transactions
        WHERE type IN ('charge', 'invoice_payment')
        GROUP BY occurred_date, source
        ORDER BY occurred_date DESC, source;

        CREATE OR REPLACE VIEW analytics.decline_analysis AS
        SELECT
            decline_code,
            COUNT(*) AS total_declines,
            COUNT(*) FILTER (WHERE source = 'stripe') AS stripe_declines,
            COUNT(*) FILTER (WHERE source = 'adyen') AS adyen_declines,
            AVG(amount_usd) AS avg_amount_usd,
            COUNT(DISTINCT customer_id) AS unique_customers
        FROM transactions
        WHERE status = 'failed' AND decline_code IS NOT NULL
        GROUP BY decline_code
        ORDER BY total_declines DESC;

        CREATE OR REPLACE VIEW analytics.disputes AS
        SELECT
            dispute_id,
            transaction_id,
            customer_id,
            amount_usd,
            dispute_status,
            occurred_at AS dispute_created_at,
            occurred_at + INTERVAL '30 days' AS due_by
        FROM transactions
        WHERE dispute_id IS NOT NULL
        ORDER BY occurred_at DESC;
    """,
    ),
    (
        "004",
        "Add indexes",
        """
        CREATE INDEX IF NOT EXISTS idx_transactions_occurred_date ON transactions(occurred_date);
        CREATE INDEX IF NOT EXISTS idx_transactions_posted_date ON transactions(posted_date);
        CREATE INDEX IF NOT EXISTS idx_transactions_customer ON transactions(customer_id);
        CREATE INDEX IF NOT EXISTS idx_transactions_type_status ON transactions(type, status);
        CREATE INDEX IF NOT EXISTS idx_transactions_source ON transactions(source);
        CREATE INDEX IF NOT EXISTS idx_transactions_dispute ON transactions(dispute_id);
        CREATE INDEX IF NOT EXISTS idx_cash_forecast_date ON ml.cash_flow_forecast(forecast_date);
        CREATE INDEX IF NOT EXISTS idx_decline_pred_customer ON ml.decline_predictions(customer_id);
        CREATE INDEX IF NOT EXISTS idx_transactions_idempotency ON transactions(idempotency_key);
    """,
    ),
    (
        "005",
        "Add forecasts alias view",
        """
        CREATE OR REPLACE VIEW analytics.forecasts AS
        SELECT
            forecast_date,
            prediction_date,
            horizon_days,
            p10_net_flow_usd,
            p50_net_flow_usd,
            p90_net_flow_usd,
            p50_inflows_usd,
            p50_outflows_usd,
            starting_cash_usd,
            p10_cumulative_cash_usd,
            p50_cumulative_cash_usd,
            p90_cumulative_cash_usd,
            p10_runway_days,
            p50_runway_days,
            p90_runway_days,
            model_version,
            model_trained_at,
            feature_set_version,
            created_at
        FROM ml.cash_flow_forecast
        WHERE forecast_date = (SELECT MAX(forecast_date) FROM ml.cash_flow_forecast)
        ORDER BY prediction_date;
    """,
    ),
    (
        "006",
        "Add explicit unique indexes for ON CONFLICT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_transactions_id
            ON transactions(transaction_id);
        CREATE UNIQUE INDEX IF NOT EXISTS ux_transactions_idempotency
            ON transactions(idempotency_key);
    """,
    ),
    (
        "007",
        "Align signed accounting in monthly_pl view",
        """
        CREATE OR REPLACE VIEW analytics.monthly_pl AS
        SELECT
            DATE_TRUNC('month', occurred_at)::DATE AS month,
            account_code,
            SUM(CASE WHEN net_amount_usd > 0 THEN net_amount_usd ELSE 0 END) AS credit_usd,
            SUM(CASE WHEN net_amount_usd < 0 THEN -net_amount_usd ELSE 0 END) AS debit_usd,
            SUM(net_amount_usd) AS net_usd
        FROM transactions
        WHERE basis = 'accrual' AND status = 'succeeded'
        GROUP BY DATE_TRUNC('month', occurred_at), account_code
        ORDER BY month, account_code;
    """,
    ),
    (
        "008",
        "Create users authentication table and ar_aging view",
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id             VARCHAR PRIMARY KEY,
            username            VARCHAR UNIQUE NOT NULL,
            password_hash       VARCHAR NOT NULL,
            salt                VARCHAR NOT NULL,
            full_name           VARCHAR NOT NULL,
            role_id             VARCHAR NOT NULL,
            created_at          TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );

        CREATE OR REPLACE VIEW analytics.ar_aging AS
        SELECT
            t.customer_id,
            c.customer_name,
            COUNT(*) AS invoice_count,
            SUM(amount_usd) AS total_outstanding_usd,
            SUM(amount_usd) FILTER (WHERE occurred_at >= NOW() - INTERVAL '30 days') AS current_usd,
            SUM(amount_usd) FILTER (WHERE occurred_at < NOW() - INTERVAL '30 days' AND occurred_at >= NOW() - INTERVAL '60 days') AS days_31_60_usd,
            SUM(amount_usd) FILTER (WHERE occurred_at < NOW() - INTERVAL '60 days' AND occurred_at >= NOW() - INTERVAL '90 days') AS days_61_90_usd,
            SUM(amount_usd) FILTER (WHERE occurred_at < NOW() - INTERVAL '90 days') AS days_90_plus_usd
        FROM transactions t
        JOIN customers c ON t.customer_id = c.customer_id
        WHERE type = 'invoice_payment' AND status IN ('pending', 'succeeded') AND basis = 'accrual'
        GROUP BY t.customer_id, c.customer_name
        ORDER BY total_outstanding_usd DESC;
    """,
    ),
    (
        "009",
        "Add ops telemetry, SLO targets, recovery outcomes, impact ledger, anomalies",
        """
        CREATE SCHEMA IF NOT EXISTS ops;

        CREATE TABLE IF NOT EXISTS ops.payment_attempts (
            attempt_id          VARCHAR PRIMARY KEY,
            transaction_id      VARCHAR NOT NULL,
            rail                VARCHAR NOT NULL,
            stage               VARCHAR NOT NULL DEFAULT 'authorize',
            attempt_no          SMALLINT NOT NULL DEFAULT 1,
            latency_ms          INTEGER NOT NULL,
            success             BOOLEAN NOT NULL,
            error_code          VARCHAR,
            attempted_at        TIMESTAMP WITH TIME ZONE NOT NULL,
            created_at          TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS ops.slo_targets (
            rail                    VARCHAR PRIMARY KEY,
            p95_target_ms           INTEGER NOT NULL,
            availability_target_pct DOUBLE PRECISION NOT NULL DEFAULT 99.5,
            updated_at              TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        );

        INSERT INTO ops.slo_targets (rail, p95_target_ms, availability_target_pct) VALUES
            ('stripe', 300, 99.5),
            ('plaid', 1500, 99.5),
            ('ach', 1500, 99.5),
            ('adyen', 300, 99.5),
            ('wire', 3000, 99.0),
            ('manual_journal', 250, 99.5)
        ON CONFLICT (rail) DO NOTHING;

        CREATE TABLE IF NOT EXISTS ops.retry_outcomes (
            outcome_id      VARCHAR PRIMARY KEY,
            transaction_id  VARCHAR NOT NULL,
            rail            VARCHAR,
            attempted_at    TIMESTAMP WITH TIME ZONE NOT NULL,
            attempt_no      SMALLINT DEFAULT 1,
            outcome         VARCHAR NOT NULL,
            recovered_usd   DOUBLE PRECISION DEFAULT 0,
            model_version   VARCHAR,
            created_at      TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS ops.impact_ledger (
            entry_id        VARCHAR PRIMARY KEY,
            category        VARCHAR NOT NULL,
            description     VARCHAR,
            amount_usd      DOUBLE PRECISION NOT NULL,
            basis           VARCHAR,
            period_start    DATE,
            period_end      DATE,
            recorded_at     TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS ml.ops_anomalies (
            anomaly_id      VARCHAR PRIMARY KEY,
            detected_at     TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            metric          VARCHAR NOT NULL,
            rail            VARCHAR,
            severity        VARCHAR NOT NULL,
            title           VARCHAR NOT NULL,
            description     TEXT,
            confidence_pct  DOUBLE PRECISION,
            status          VARCHAR DEFAULT 'open',
            z_score         DOUBLE PRECISION,
            metadata_json   JSONB
        );

        CREATE INDEX IF NOT EXISTS idx_attempts_rail_time
            ON ops.payment_attempts(rail, attempted_at);
        CREATE INDEX IF NOT EXISTS idx_attempts_transaction
            ON ops.payment_attempts(transaction_id);
        CREATE INDEX IF NOT EXISTS idx_attempts_latency
            ON ops.payment_attempts(latency_ms);
        CREATE INDEX IF NOT EXISTS idx_retry_outcomes_txn
            ON ops.retry_outcomes(transaction_id);
        CREATE INDEX IF NOT EXISTS idx_ops_anomalies_detected
            ON ml.ops_anomalies(detected_at);
    """,
    ),
    (
        "010",
        "Add server sessions, dated FX rates, minor-unit generated USD cols, reconciliation, double-entry journal, and audit tables",
        """
        CREATE SCHEMA IF NOT EXISTS audit;

        ALTER TABLE transactions ADD COLUMN IF NOT EXISTS fx_rate_source VARCHAR;
        ALTER TABLE transactions ADD COLUMN IF NOT EXISTS fx_rate_date DATE;
        ALTER TABLE transactions ADD COLUMN IF NOT EXISTS provenance VARCHAR NOT NULL DEFAULT 'observed';

        UPDATE transactions
        SET provenance = 'simulated'
        WHERE (batch_id LIKE 'demo_%' OR batch_id LIKE 'batch_%')
          AND provenance = 'observed';

        UPDATE transactions
        SET fx_rate = 1.0870, fx_rate_source = 'ecb_reference_corrected', fx_rate_date = COALESCE(occurred_date, CURRENT_DATE)
        WHERE currency = 'EUR' AND fx_rate = 0.92;

        UPDATE transactions
        SET fx_rate = 1.2658, fx_rate_source = 'boe_reference_corrected', fx_rate_date = COALESCE(occurred_date, CURRENT_DATE)
        WHERE currency = 'GBP' AND fx_rate = 0.79;

        UPDATE transactions
        SET fx_rate_source = COALESCE(fx_rate_source, CASE WHEN currency = 'USD' THEN 'base_usd' ELSE 'legacy_static' END),
            fx_rate_date = COALESCE(fx_rate_date, occurred_date)
        WHERE fx_rate_source IS NULL;

        DROP VIEW IF EXISTS analytics.daily_cash_position CASCADE;
        DROP VIEW IF EXISTS analytics.monthly_pl CASCADE;
        DROP VIEW IF EXISTS analytics.revenue_by_product CASCADE;
        DROP VIEW IF EXISTS analytics.decline_analysis CASCADE;
        DROP VIEW IF EXISTS analytics.disputes CASCADE;
        DROP VIEW IF EXISTS analytics.ar_aging CASCADE;

        ALTER TABLE transactions DROP COLUMN IF EXISTS amount_usd;
        ALTER TABLE transactions DROP COLUMN IF EXISTS net_amount_usd;
        ALTER TABLE transactions DROP COLUMN IF EXISTS fee_amount_usd;

        ALTER TABLE transactions ADD COLUMN amount_usd DOUBLE PRECISION GENERATED ALWAYS AS (
            CASE
                WHEN currency IN ('BIF','CLP','DJF','GNF','ISK','JPY','KMF','KRW','PYG','RWF','UGX','VND','VUV','XAF','XOF','XPF')
                    THEN amount * fx_rate
                WHEN currency IN ('BHD','IQD','JOD','KWD','LYD','OMR','TND')
                    THEN amount * fx_rate / 1000.0
                ELSE amount * fx_rate / 100.0
            END
        ) STORED;

        ALTER TABLE transactions ADD COLUMN net_amount_usd DOUBLE PRECISION GENERATED ALWAYS AS (
            CASE
                WHEN currency IN ('BIF','CLP','DJF','GNF','ISK','JPY','KMF','KRW','PYG','RWF','UGX','VND','VUV','XAF','XOF','XPF')
                    THEN net_amount * fx_rate
                WHEN currency IN ('BHD','IQD','JOD','KWD','LYD','OMR','TND')
                    THEN net_amount * fx_rate / 1000.0
                ELSE net_amount * fx_rate / 100.0
            END
        ) STORED;

        ALTER TABLE transactions ADD COLUMN fee_amount_usd DOUBLE PRECISION GENERATED ALWAYS AS (
            CASE
                WHEN currency IN ('BIF','CLP','DJF','GNF','ISK','JPY','KMF','KRW','PYG','RWF','UGX','VND','VUV','XAF','XOF','XPF')
                    THEN fee_amount * fx_rate
                WHEN currency IN ('BHD','IQD','JOD','KWD','LYD','OMR','TND')
                    THEN fee_amount * fx_rate / 1000.0
                ELSE fee_amount * fx_rate / 100.0
            END
        ) STORED;

        CREATE OR REPLACE VIEW analytics.daily_cash_position AS
        SELECT
            posted_date AS date,
            SUM(CASE WHEN net_amount_usd > 0 THEN net_amount_usd ELSE 0 END) AS inflows_usd,
            SUM(CASE WHEN net_amount_usd < 0 THEN -net_amount_usd ELSE 0 END) AS outflows_usd,
            SUM(net_amount_usd) AS net_flow_usd,
            SUM(SUM(net_amount_usd)) OVER (ORDER BY posted_date ROWS UNBOUNDED PRECEDING) AS cumulative_cash_usd
        FROM transactions
        WHERE basis = 'cash' AND status = 'succeeded'
        GROUP BY posted_date
        ORDER BY posted_date;

        CREATE OR REPLACE VIEW analytics.monthly_pl AS
        SELECT
            DATE_TRUNC('month', occurred_at)::DATE AS month,
            account_code,
            SUM(CASE WHEN net_amount_usd > 0 THEN net_amount_usd ELSE 0 END) AS credit_usd,
            SUM(CASE WHEN net_amount_usd < 0 THEN -net_amount_usd ELSE 0 END) AS debit_usd,
            SUM(net_amount_usd) AS net_usd
        FROM transactions
        WHERE basis = 'accrual' AND status = 'succeeded'
        GROUP BY DATE_TRUNC('month', occurred_at), account_code
        ORDER BY month, account_code;

        CREATE OR REPLACE VIEW analytics.revenue_by_product AS
        SELECT
            DATE_TRUNC('month', occurred_at)::DATE AS month,
            product_line,
            SUM(amount_usd) FILTER (WHERE type IN ('charge', 'invoice_payment') AND status = 'succeeded') AS revenue_usd,
            SUM(amount_usd) FILTER (WHERE type = 'refund' AND status = 'succeeded') AS refunds_usd,
            SUM(amount_usd) FILTER (WHERE type IN ('charge', 'invoice_payment') AND status = 'succeeded') -
            COALESCE(SUM(amount_usd) FILTER (WHERE type = 'refund' AND status = 'succeeded'), 0) AS net_revenue_usd
        FROM transactions
        WHERE basis = 'accrual' AND product_line IS NOT NULL
        GROUP BY DATE_TRUNC('month', occurred_at), product_line
        ORDER BY month, product_line;

        CREATE OR REPLACE VIEW analytics.decline_analysis AS
        SELECT
            decline_code,
            COUNT(*) AS total_declines,
            COUNT(*) FILTER (WHERE source = 'stripe') AS stripe_declines,
            COUNT(*) FILTER (WHERE source = 'adyen') AS adyen_declines,
            AVG(amount_usd) AS avg_amount_usd,
            COUNT(DISTINCT customer_id) AS unique_customers
        FROM transactions
        WHERE status = 'failed' AND decline_code IS NOT NULL
        GROUP BY decline_code
        ORDER BY total_declines DESC;

        CREATE OR REPLACE VIEW analytics.disputes AS
        SELECT
            dispute_id,
            transaction_id,
            customer_id,
            amount_usd,
            dispute_status,
            occurred_at AS dispute_created_at,
            occurred_at + INTERVAL '30 days' AS due_by
        FROM transactions
        WHERE dispute_id IS NOT NULL
        ORDER BY occurred_at DESC;

        CREATE OR REPLACE VIEW analytics.ar_aging AS
        SELECT
            t.customer_id,
            c.customer_name,
            COUNT(*) AS invoice_count,
            SUM(amount_usd) AS total_outstanding_usd,
            SUM(amount_usd) FILTER (WHERE occurred_at >= NOW() - INTERVAL '30 days') AS current_usd,
            SUM(amount_usd) FILTER (WHERE occurred_at < NOW() - INTERVAL '30 days' AND occurred_at >= NOW() - INTERVAL '60 days') AS days_31_60_usd,
            SUM(amount_usd) FILTER (WHERE occurred_at < NOW() - INTERVAL '60 days' AND occurred_at >= NOW() - INTERVAL '90 days') AS days_61_90_usd,
            SUM(amount_usd) FILTER (WHERE occurred_at < NOW() - INTERVAL '90 days') AS days_90_plus_usd
        FROM transactions t
        JOIN customers c ON t.customer_id = c.customer_id
        WHERE type = 'invoice_payment' AND status IN ('pending', 'succeeded') AND basis = 'accrual'
        GROUP BY t.customer_id, c.customer_name
        ORDER BY total_outstanding_usd DESC;

        CREATE TABLE IF NOT EXISTS auth_sessions (
            session_id          VARCHAR PRIMARY KEY,
            token_hash          VARCHAR UNIQUE NOT NULL,
            user_id             VARCHAR NOT NULL,
            username            VARCHAR NOT NULL,
            role_id             VARCHAR NOT NULL,
            created_at          TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            expires_at          TIMESTAMP WITH TIME ZONE NOT NULL,
            revoked_at          TIMESTAMP WITH TIME ZONE
        );

        CREATE TABLE IF NOT EXISTS fx_rates (
            rate_id             VARCHAR PRIMARY KEY,
            currency            CHAR(3) NOT NULL,
            quote_currency      CHAR(3) NOT NULL DEFAULT 'USD',
            rate_date           DATE NOT NULL,
            rate                DOUBLE PRECISION NOT NULL CHECK (rate > 0),
            source              VARCHAR NOT NULL,
            created_at          TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            UNIQUE (currency, quote_currency, rate_date, source)
        );

        INSERT INTO fx_rates (rate_id, currency, quote_currency, rate_date, rate, source) VALUES
            ('fx_usd_20250101', 'USD', 'USD', '2025-01-01', 1.0, 'base_usd'),
            ('fx_eur_20250101', 'EUR', 'USD', '2025-01-01', 1.0870, 'ecb_reference'),
            ('fx_gbp_20250101', 'GBP', 'USD', '2025-01-01', 1.2658, 'boe_reference'),
            ('fx_cad_20250101', 'CAD', 'USD', '2025-01-01', 0.7300, 'boc_reference'),
            ('fx_aud_20250101', 'AUD', 'USD', '2025-01-01', 0.6500, 'rba_reference'),
            ('fx_jpy_20250101', 'JPY', 'USD', '2025-01-01', 0.0067, 'boj_reference'),
            ('fx_chf_20250101', 'CHF', 'USD', '2025-01-01', 1.1300, 'snb_reference'),
            ('fx_cny_20250101', 'CNY', 'USD', '2025-01-01', 0.1380, 'pboc_reference'),
            ('fx_inr_20250101', 'INR', 'USD', '2025-01-01', 0.0119, 'rbi_reference'),
            ('fx_sgd_20250101', 'SGD', 'USD', '2025-01-01', 0.7450, 'mas_reference'),
            ('fx_krw_20250101', 'KRW', 'USD', '2025-01-01', 0.00072, 'bok_reference'),
            ('fx_bhd_20250101', 'BHD', 'USD', '2025-01-01', 2.6525, 'cbb_reference'),
            ('fx_kwd_20250101', 'KWD', 'USD', '2025-01-01', 3.2500, 'cbk_reference'),
            ('fx_omr_20250101', 'OMR', 'USD', '2025-01-01', 2.5974, 'cbo_reference')
        ON CONFLICT (currency, quote_currency, rate_date, source) DO NOTHING;

        CREATE TABLE IF NOT EXISTS settlement_matches (
            match_id                VARCHAR PRIMARY KEY,
            payout_transaction_id   VARCHAR NOT NULL,
            settlement_reference    VARCHAR NOT NULL,
            allocation_mode         VARCHAR NOT NULL DEFAULT 'single',
            expected_amount_minor   BIGINT NOT NULL,
            matched_amount_minor    BIGINT NOT NULL,
            amount_difference_minor BIGINT NOT NULL DEFAULT 0,
            currency                CHAR(3) NOT NULL,
            status                  VARCHAR NOT NULL,
            ambiguity_reason        TEXT,
            confirmed_by            VARCHAR,
            confirmed_at            TIMESTAMP WITH TIME ZONE,
            superseded_by_match_id  VARCHAR,
            notes                   TEXT,
            created_at              TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS settlement_allocations (
            allocation_id           VARCHAR PRIMARY KEY,
            match_id                VARCHAR NOT NULL REFERENCES settlement_matches(match_id) ON DELETE CASCADE,
            settlement_reference    VARCHAR NOT NULL,
            payout_transaction_id   VARCHAR NOT NULL,
            allocated_amount_minor  BIGINT NOT NULL CHECK (allocated_amount_minor > 0),
            currency                CHAR(3) NOT NULL,
            created_at              TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS journal_entries (
            entry_id                VARCHAR PRIMARY KEY,
            reference_txn_id        VARCHAR,
            description             TEXT NOT NULL,
            currency                CHAR(3) NOT NULL,
            entry_date              DATE NOT NULL,
            status                  VARCHAR NOT NULL DEFAULT 'posted',
            reverses_entry_id       VARCHAR,
            created_by              VARCHAR NOT NULL,
            created_at              TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS journal_lines (
            line_id                 VARCHAR PRIMARY KEY,
            entry_id                VARCHAR NOT NULL REFERENCES journal_entries(entry_id) ON DELETE CASCADE,
            account_code            VARCHAR NOT NULL,
            side                    VARCHAR NOT NULL CHECK (side IN ('debit', 'credit')),
            amount_minor            BIGINT NOT NULL CHECK (amount_minor > 0),
            currency                CHAR(3) NOT NULL,
            fx_rate                 DOUBLE PRECISION NOT NULL CHECK (fx_rate > 0),
            amount_usd              DOUBLE PRECISION NOT NULL
        );

        CREATE TABLE IF NOT EXISTS audit.admin_actions (
            action_id       VARCHAR PRIMARY KEY,
            actor_username  VARCHAR NOT NULL,
            actor_role      VARCHAR NOT NULL,
            action_type     VARCHAR NOT NULL,
            target_resource VARCHAR,
            details_json    JSONB,
            created_at      TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions(username);
        CREATE INDEX IF NOT EXISTS idx_fx_rates_lookup ON fx_rates(currency, quote_currency, rate_date DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS ux_confirmed_payout_match
            ON settlement_matches(payout_transaction_id) WHERE status = 'confirmed';
        CREATE UNIQUE INDEX IF NOT EXISTS ux_confirmed_settlement_single
            ON settlement_matches(settlement_reference) WHERE status = 'confirmed' AND allocation_mode = 'single';
        CREATE INDEX IF NOT EXISTS idx_journal_lines_entry ON journal_lines(entry_id);
        CREATE INDEX IF NOT EXISTS idx_admin_actions_created ON audit.admin_actions(created_at DESC);
    """,
    ),
    (
        "011",
        "Add durable event_inbox, ingestion_checkpoints, replay_runs, daily_cash_summary, and dirty_periods",
        """
        CREATE TABLE IF NOT EXISTS event_inbox (
            inbox_id            VARCHAR PRIMARY KEY,
            provider            VARCHAR NOT NULL,
            provider_event_id   VARCHAR NOT NULL,
            schema_version      VARCHAR NOT NULL DEFAULT '1.0',
            receipt_time        TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            event_time          TIMESTAMP WITH TIME ZONE NOT NULL,
            processing_state    VARCHAR NOT NULL DEFAULT 'received',
            payload_reference   VARCHAR,
            payload_json        JSONB,
            payload_sha256      VARCHAR NOT NULL,
            retain_until        TIMESTAMP WITH TIME ZONE NOT NULL,
            payload_purged_at   TIMESTAMP WITH TIME ZONE,
            attempt_count       INTEGER NOT NULL DEFAULT 0,
            max_attempts        INTEGER NOT NULL DEFAULT 3,
            next_retry_at       TIMESTAMP WITH TIME ZONE,
            failure_details     TEXT,
            quarantined_at      TIMESTAMP WITH TIME ZONE,
            processed_at        TIMESTAMP WITH TIME ZONE,
            checkpoint_seq      BIGSERIAL,
            UNIQUE (provider, provider_event_id)
        );

        CREATE TABLE IF NOT EXISTS ingestion_checkpoints (
            checkpoint_name     VARCHAR PRIMARY KEY,
            last_checkpoint_seq BIGINT NOT NULL DEFAULT 0,
            last_event_time     TIMESTAMP WITH TIME ZONE,
            updated_at          TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS replay_runs (
            replay_id                   VARCHAR PRIMARY KEY,
            requested_by                VARCHAR NOT NULL,
            provider                    VARCHAR,
            window_start                TIMESTAMP WITH TIME ZONE,
            window_end                  TIMESTAMP WITH TIME ZONE,
            max_events                  INTEGER NOT NULL,
            events_scanned              INTEGER NOT NULL DEFAULT 0,
            events_replayed             INTEGER NOT NULL DEFAULT 0,
            events_skipped_idempotent   INTEGER NOT NULL DEFAULT 0,
            events_quarantined          INTEGER NOT NULL DEFAULT 0,
            status                      VARCHAR NOT NULL,
            details_json                JSONB,
            started_at                  TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            completed_at                TIMESTAMP WITH TIME ZONE
        );

        CREATE TABLE IF NOT EXISTS analytics.daily_cash_summary (
            cash_date           DATE PRIMARY KEY,
            inflows_usd         DOUBLE PRECISION NOT NULL DEFAULT 0,
            outflows_usd        DOUBLE PRECISION NOT NULL DEFAULT 0,
            net_flow_usd        DOUBLE PRECISION NOT NULL DEFAULT 0,
            cumulative_cash_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
            txn_count           INTEGER NOT NULL DEFAULT 0,
            recomputed_at       TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS dirty_periods (
            affected_date       DATE PRIMARY KEY,
            reason              VARCHAR NOT NULL,
            marked_at           TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            recomputed_at       TIMESTAMP WITH TIME ZONE
        );

        CREATE INDEX IF NOT EXISTS idx_event_inbox_state_seq ON event_inbox(processing_state, checkpoint_seq);
        CREATE INDEX IF NOT EXISTS idx_event_inbox_event_time ON event_inbox(event_time);
        CREATE INDEX IF NOT EXISTS idx_dirty_periods_pending ON dirty_periods(affected_date) WHERE recomputed_at IS NULL;
    """,
    ),
    (
        "012",
        "Add extended ML model_versions, promotion_history, pipeline_runs, feature_snapshots, and lineage columns",
        """
        ALTER TABLE ml.cash_flow_forecast ADD COLUMN IF NOT EXISTS event_cutoff TIMESTAMP WITH TIME ZONE;
        ALTER TABLE ml.decline_predictions ADD COLUMN IF NOT EXISTS feature_version VARCHAR;
        ALTER TABLE ml.decline_predictions ADD COLUMN IF NOT EXISTS event_cutoff TIMESTAMP WITH TIME ZONE;

        CREATE TABLE IF NOT EXISTS ml.model_versions (
            model_name                  VARCHAR NOT NULL,
            version                     VARCHAR NOT NULL,
            stage                       VARCHAR NOT NULL DEFAULT 'candidate',
            artifact_path               VARCHAR NOT NULL,
            artifact_sha256             VARCHAR NOT NULL,
            dataset_snapshot_id         VARCHAR NOT NULL,
            feature_definition_version  VARCHAR NOT NULL,
            git_revision                VARCHAR NOT NULL,
            dependency_versions_json    JSONB NOT NULL DEFAULT '{}'::jsonb,
            training_params_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
            metrics_json                JSONB NOT NULL DEFAULT '{}'::jsonb,
            baseline_comparison_json    JSONB NOT NULL DEFAULT '{}'::jsonb,
            feature_columns             VARCHAR[] NOT NULL,
            target_column               VARCHAR,
            is_legacy                   BOOLEAN NOT NULL DEFAULT FALSE,
            trained_at                  TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            promoted_at                 TIMESTAMP WITH TIME ZONE,
            created_at                  TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            PRIMARY KEY (model_name, version)
        );

        CREATE TABLE IF NOT EXISTS ml.promotion_history (
            promotion_id        VARCHAR PRIMARY KEY,
            model_name          VARCHAR NOT NULL,
            from_version        VARCHAR,
            to_version          VARCHAR NOT NULL,
            from_stage          VARCHAR,
            to_stage            VARCHAR NOT NULL,
            actor_username      VARCHAR NOT NULL,
            reason              TEXT NOT NULL,
            gate_summary_json   JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at          TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS ml.pipeline_runs (
            run_id                      VARCHAR PRIMARY KEY,
            model_name                  VARCHAR NOT NULL,
            stage                       VARCHAR NOT NULL,
            status                      VARCHAR NOT NULL,
            candidate_version           VARCHAR,
            dataset_snapshot_id         VARCHAR,
            feature_definition_version  VARCHAR,
            failure_reason              TEXT,
            stage_timings_json          JSONB NOT NULL DEFAULT '{}'::jsonb,
            metrics_json                JSONB NOT NULL DEFAULT '{}'::jsonb,
            started_at                  TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            completed_at                TIMESTAMP WITH TIME ZONE
        );

        CREATE TABLE IF NOT EXISTS ml.feature_snapshots (
            snapshot_id                 VARCHAR PRIMARY KEY,
            model_name                  VARCHAR NOT NULL,
            feature_definition_version  VARCHAR NOT NULL,
            event_cutoff_at             TIMESTAMP WITH TIME ZONE NOT NULL,
            data_availability_at        TIMESTAMP WITH TIME ZONE NOT NULL,
            row_count                   INTEGER NOT NULL,
            checksum_sha256             VARCHAR NOT NULL,
            created_at                  TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE UNIQUE INDEX IF NOT EXISTS ux_ml_one_production_per_model
            ON ml.model_versions(model_name) WHERE stage = 'production';
        CREATE INDEX IF NOT EXISTS idx_ml_pipeline_runs_model ON ml.pipeline_runs(model_name, started_at DESC);
        CREATE INDEX IF NOT EXISTS idx_ml_promotion_history_model ON ml.promotion_history(model_name, created_at DESC);
    """,
    ),
    (
        "013",
        "Add Phase 4 ops experiments, assignments, impact ledger lineage, SLO breaches, and dispute actions",
        """
        ALTER TABLE ops.impact_ledger ADD COLUMN IF NOT EXISTS entry_type VARCHAR NOT NULL DEFAULT 'simulated';
        ALTER TABLE ops.impact_ledger ADD COLUMN IF NOT EXISTS cohort VARCHAR;
        ALTER TABLE ops.impact_ledger ADD COLUMN IF NOT EXISTS formula_version VARCHAR NOT NULL DEFAULT 'v1.0';
        ALTER TABLE ops.impact_ledger ADD COLUMN IF NOT EXISTS fees_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0;
        ALTER TABLE ops.impact_ledger ADD COLUMN IF NOT EXISTS evidence_ref VARCHAR;
        ALTER TABLE ops.impact_ledger ADD COLUMN IF NOT EXISTS invoice_id VARCHAR;

        CREATE TABLE IF NOT EXISTS ops.experiments (
            experiment_id       VARCHAR PRIMARY KEY,
            name                VARCHAR NOT NULL,
            hypothesis          TEXT NOT NULL,
            status              VARCHAR NOT NULL DEFAULT 'shadow',
            control_policy      VARCHAR NOT NULL,
            candidate_policy    VARCHAR NOT NULL,
            min_sample_size     INTEGER NOT NULL DEFAULT 50,
            maturity_days       INTEGER NOT NULL DEFAULT 7,
            stop_rule_json      JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at          TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            stopped_at          TIMESTAMP WITH TIME ZONE
        );

        CREATE TABLE IF NOT EXISTS ops.experiment_assignments (
            experiment_id       VARCHAR NOT NULL REFERENCES ops.experiments(experiment_id) ON DELETE CASCADE,
            invoice_id          VARCHAR NOT NULL,
            customer_id         VARCHAR,
            cohort              VARCHAR NOT NULL CHECK (cohort IN ('control', 'candidate')),
            assigned_at         TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            mature_at           TIMESTAMP WITH TIME ZONE NOT NULL,
            outcome             VARCHAR DEFAULT 'pending',
            gross_recovered_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            fees_usd            DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            net_recovered_usd   DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            attempt_count       INTEGER NOT NULL DEFAULT 0,
            duplicate_prevented BOOLEAN NOT NULL DEFAULT FALSE,
            PRIMARY KEY (experiment_id, invoice_id)
        );

        CREATE TABLE IF NOT EXISTS ops.slo_breaches (
            breach_id                   VARCHAR PRIMARY KEY,
            rail                        VARCHAR NOT NULL,
            stage                       VARCHAR NOT NULL,
            window_start                TIMESTAMP WITH TIME ZONE NOT NULL,
            window_end                  TIMESTAMP WITH TIME ZONE NOT NULL,
            measured_p95_ms             DOUBLE PRECISION NOT NULL,
            target_p95_ms               INTEGER NOT NULL,
            error_budget_consumed_pct   DOUBLE PRECISION NOT NULL,
            created_at                  TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS ops.dispute_actions (
            action_id           VARCHAR PRIMARY KEY,
            dispute_id          VARCHAR NOT NULL,
            transaction_id      VARCHAR NOT NULL,
            evidence_ready      BOOLEAN NOT NULL DEFAULT FALSE,
            action_taken        VARCHAR NOT NULL,
            outcome             VARCHAR DEFAULT 'pending',
            deadline_breached   BOOLEAN NOT NULL DEFAULT FALSE,
            acted_by            VARCHAR NOT NULL,
            acted_at            TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE UNIQUE INDEX IF NOT EXISTS ux_ops_impact_invoice_once
            ON ops.impact_ledger(invoice_id) WHERE invoice_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_ops_exp_assign_cohort ON ops.experiment_assignments(experiment_id, cohort);
    """,
    ),
    (
        "014",
        "Add Phase 5 ml.serving_logs, ml.drift_reports, aiops.incidents, and aiops.incident_timeline",
        """
        CREATE SCHEMA IF NOT EXISTS aiops;

        CREATE TABLE IF NOT EXISTS ml.serving_logs (
            log_id              VARCHAR PRIMARY KEY,
            model_name          VARCHAR NOT NULL,
            model_version       VARCHAR NOT NULL,
            rollout_assignment  VARCHAR NOT NULL DEFAULT 'production',
            input_hash          VARCHAR NOT NULL,
            latency_ms          DOUBLE PRECISION NOT NULL,
            status              VARCHAR NOT NULL,
            shadow_version      VARCHAR,
            shadow_diff         DOUBLE PRECISION,
            created_at          TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS ml.drift_reports (
            report_id           VARCHAR PRIMARY KEY,
            model_name          VARCHAR NOT NULL,
            sample_size         INTEGER NOT NULL,
            psi_score           DOUBLE PRECISION,
            ks_stat             DOUBLE PRECISION,
            ks_p_value          DOUBLE PRECISION,
            calibration_ece     DOUBLE PRECISION,
            scoring_age_hours   DOUBLE PRECISION,
            breach_sustained    BOOLEAN NOT NULL DEFAULT FALSE,
            status              VARCHAR NOT NULL,
            details_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at          TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS aiops.incidents (
            incident_id         VARCHAR PRIMARY KEY,
            title               VARCHAR NOT NULL,
            severity            VARCHAR NOT NULL,
            state               VARCHAR NOT NULL DEFAULT 'open',
            owner               VARCHAR,
            runbook             TEXT,
            rail                VARCHAR,
            source_signal       VARCHAR,
            hypotheses_json     JSONB NOT NULL DEFAULT '[]'::jsonb,
            onset_at            TIMESTAMP WITH TIME ZONE NOT NULL,
            detected_at         TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            acknowledged_at     TIMESTAMP WITH TIME ZONE,
            resolved_at         TIMESTAMP WITH TIME ZONE,
            mttd_seconds        DOUBLE PRECISION,
            mtta_seconds        DOUBLE PRECISION,
            mttr_seconds        DOUBLE PRECISION,
            resolution_notes    TEXT
        );

        CREATE TABLE IF NOT EXISTS aiops.incident_timeline (
            timeline_id         VARCHAR PRIMARY KEY,
            incident_id         VARCHAR NOT NULL REFERENCES aiops.incidents(incident_id) ON DELETE CASCADE,
            event_type          VARCHAR NOT NULL,
            actor               VARCHAR NOT NULL,
            message             TEXT NOT NULL,
            created_at          TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_ml_serving_logs_created ON ml.serving_logs(model_name, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_aiops_incidents_state ON aiops.incidents(state, detected_at DESC);
    """,
    ),
    (
        "015",
        "Add PIT history/linkage columns, immutable feature snapshot paths, and evaluation gate enforcement column",
        """
        ALTER TABLE transactions ADD COLUMN IF NOT EXISTS invoice_id VARCHAR;
        ALTER TABLE transactions ADD COLUMN IF NOT EXISTS original_transaction_id VARCHAR;
        ALTER TABLE transactions ADD COLUMN IF NOT EXISTS last_event_time TIMESTAMP WITH TIME ZONE;
        ALTER TABLE transactions ADD COLUMN IF NOT EXISTS last_event_version INTEGER NOT NULL DEFAULT 1;

        CREATE TABLE IF NOT EXISTS transactions_history (
            history_id          VARCHAR PRIMARY KEY,
            transaction_id      VARCHAR NOT NULL,
            version_seq         INTEGER NOT NULL DEFAULT 1,
            valid_from          TIMESTAMP WITH TIME ZONE NOT NULL,
            valid_to            TIMESTAMP WITH TIME ZONE,
            status              VARCHAR NOT NULL,
            amount              BIGINT NOT NULL,
            net_amount          BIGINT NOT NULL,
            fee_amount          BIGINT NOT NULL,
            amount_usd          DOUBLE PRECISION NOT NULL,
            decline_code        VARCHAR,
            ingested_at         TIMESTAMP WITH TIME ZONE NOT NULL,
            recorded_at         TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );

        ALTER TABLE ml.feature_snapshots ADD COLUMN IF NOT EXISTS snapshot_path VARCHAR;
        ALTER TABLE ml.model_versions ADD COLUMN IF NOT EXISTS evaluation_passed BOOLEAN NOT NULL DEFAULT FALSE;
        UPDATE ml.model_versions SET evaluation_passed = TRUE WHERE stage = 'production';

        CREATE INDEX IF NOT EXISTS idx_transactions_invoice_id ON transactions(invoice_id);
        CREATE INDEX IF NOT EXISTS idx_transactions_orig_txn ON transactions(original_transaction_id);
        CREATE INDEX IF NOT EXISTS idx_txn_history_pit ON transactions_history(transaction_id, valid_from, valid_to);
    """,
    ),
]


def ensure_migration_table(conn: Any) -> None:
    """Create migration tracking table if not exists."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version VARCHAR PRIMARY KEY,
            description VARCHAR NOT NULL,
            applied_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            checksum VARCHAR
        )
    """)


def get_applied_migrations(conn: Any) -> set[str]:
    """Get set of already applied migration versions."""
    try:
        rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
        return {r[0] for r in rows}
    except Exception:
        return set()


def apply_migration(conn: Any, version: str, description: str, sql: str) -> None:
    """Apply a single migration atomically."""
    console.log(f"Applying migration {version}: {description}")
    with conn.transaction():
        conn.execute(sql)
        conn.execute(
            """
            INSERT INTO schema_migrations (version, description, checksum)
            VALUES (%s, %s, %s)
            ON CONFLICT (version) DO UPDATE SET
                description = EXCLUDED.description,
                applied_at = NOW(),
                checksum = EXCLUDED.checksum
        """,
            [version, description, str(hash(sql))],
        )


def run_migrations(conn: Any) -> list[str]:
    """Apply all pending migrations to the database connection."""
    ensure_migration_table(conn)
    applied = get_applied_migrations(conn)
    newly_applied = []
    for version, description, sql in MIGRATIONS:
        if version not in applied:
            apply_migration(conn, version, description, sql)
            newly_applied.append(version)
    return newly_applied


def main():
    parser = argparse.ArgumentParser(description="Run PostgreSQL database migrations")
    parser.add_argument(
        "--db-url",
        "--db",
        dest="db_url",
        default=None,
        help="PostgreSQL connection URL (defaults to DATABASE_URL env var)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Show what would be applied")
    args = parser.parse_args()

    url = normalize_database_url(args.db_url)
    console.rule("[bold blue]LedgerFlow PostgreSQL Migrations[/bold blue]")

    conn = open_direct_conn(url)
    try:
        ensure_migration_table(conn)
        applied = get_applied_migrations(conn)

        console.log(f"Already applied: {sorted(applied)}")

        for version, description, sql in MIGRATIONS:
            if version in applied:
                console.log(f"[dim]Skip {version}: {description}[/dim]")
                continue

            if args.dry_run:
                console.log(f"[yellow]Would apply {version}: {description}[/yellow]")
            else:
                apply_migration(conn, version, description, sql)
                console.log(f"[green][OK] Applied {version}: {description}[/green]")
    finally:
        conn.close()

    console.rule("[bold green]Migrations complete![/bold green]")


if __name__ == "__main__":
    main()
