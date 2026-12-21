"""Slow report paths: equivalence and query-count guards on synthetic data.

Production trace, 2026-09-12: GET /api/rightsizing/plan took 55.8 s,
/api/reports/workload 8.3 s and /api/reports/focus-analytics 4.4 s. The
fixes narrow what the plan evidence scan reads, stop re-deriving the
opportunity pipeline fourteen times per call, and fold four full scans of
the FOCUS history into one. None of them may change a result, so every
test here compares the optimized path with the legacy one on the same
synthetic estate.

The estate is realistic in shape (400 VMs across 9 subscriptions, 45 days
of telemetry, three months of FOCUS charges with superseded month-to-date
exports, a minority-currency subscription, committed rows priced from the
price sheet) and deliberately tie-free: amounts are exact binary fractions
and every ordering key is distinct, so float sums and tie-breaks cannot
depend on row order and "identical" means identical. All data is synthetic.

Set FLUX_PERF_BENCHMARK=1 to also print legacy-vs-new timings.
"""
from __future__ import annotations

import os
import re
import shutil
import threading
import time
import unittest
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator
from unittest import mock

from api.database import FluxDatabase
from api.valuation import monthly_run_rate

VMS = 400
OTHER_RESOURCES = 480
TELEMETRY_DAYS = 45
ANCHOR = "DATE '2026-09-11'"
FOCUS_START = "DATE '2026-06-13'"
SUBSCRIPTION = "printf('%08d-0000-4000-8000-%012d', {0}, {0})"

# One full evaluation of the opportunity CTE chain. Every read in
# opportunities() selects FROM opportunity_actionable, so the chain always
# defines it; the materialized reads alias the temp table with
# "opportunity_actionable AS NOT MATERIALIZED (", which does not match. (The
# chain's first CTE is not a stable marker: it was renamed when
# actualMonthlyCost became a month-to-date run rate.)
OPPORTUNITY_CHAIN_MARKER = "opportunity_actionable AS ("
PLAN_EVIDENCE_MARKER = "focus_vm_charges AS ("


def _sub(expression: str) -> str:
    return SUBSCRIPTION.format(expression)


ESTATE_SQL = [
    f"""
    CREATE TEMP TABLE est_vms AS
    SELECT i, i % 9 AS s, {_sub('i % 9')} AS sub_id,
           'rg-' || (i % 23) AS rg,
           ['westus3','eastus','uksouth','westeurope','northeurope','eastus2','centralus'][1 + i % 7] AS region,
           i % 7 AS region_idx,
           ['Standard_D4s_v5','Standard_D8s_v5','Standard_E4s_v5','Standard_B2ms','Standard_F4s_v2','Standard_D2as_v5'][1 + i % 6] AS sku,
           i % 6 AS sku_idx,
           'vm-' || lpad(i::VARCHAR, 4, '0') AS name,
           '/subscriptions/' || {_sub('i % 9')} || '/resourceGroups/RG-' || (i % 23)
               || '/providers/Microsoft.Compute/virtualMachines/VM-' || lpad(i::VARCHAR, 4, '0') AS arm_id
    FROM range({VMS}) t(i)
    """,
    f"""
    CREATE TEMP TABLE est_other AS
    SELECT i, i % 9 AS s, {_sub('i % 9')} AS sub_id, 'rg-' || (i % 23) AS rg,
           ['westus3','eastus','uksouth','westeurope','northeurope','global'][1 + i % 6] AS region,
           ['microsoft.compute/disks','microsoft.compute/disks',
            'microsoft.network/publicipaddresses','microsoft.network/networkinterfaces'][1 + i % 4] AS resource_type,
           'res-' || lpad(i::VARCHAR, 5, '0') AS name
    FROM range({OTHER_RESOURCES}) t(i)
    """,
    f"""
    CREATE TEMP TABLE est_days AS
    SELECT CAST(range AS DATE) AS day
    FROM range(CAST({FOCUS_START} AS TIMESTAMP), CAST({ANCHOR} + 1 AS TIMESTAMP), INTERVAL 1 DAY)
    """,
    f"""
    INSERT INTO source_sync_state VALUES
      ('arg-old', timezone('UTC', TIMESTAMP '2026-09-04 06:00'), 'AzureResourceGraph', 'configured-subscriptions', 1),
      ('arg-latest', timezone('UTC', TIMESTAMP '2026-09-11 06:00'), 'AzureResourceGraph', 'configured-subscriptions', 1);

    INSERT INTO resource_snapshots
    SELECT snap.snapshot_id, snap.observed_at,
           CASE WHEN v.i % 7 = 0 THEN v.arm_id ELSE lower(v.arm_id) END,
           v.name,
           CASE WHEN v.i % 11 = 0 THEN 'Microsoft.Compute/virtualMachines' ELSE 'microsoft.compute/virtualmachines' END,
           v.sub_id, 'Subscription ' || v.s, v.rg, v.region, '', v.sku, 'Succeeded', '',
           CASE WHEN v.i % 4 = 0 THEN '{{"owner":"team-' || (v.i % 13) || '"}}' ELSE '{{}}' END,
           40 + v.i * 0.5, 'retail', NULL, NULL, NULL, NULL, NULL,
           json_object('osType', CASE WHEN v.i % 3 = 0 THEN 'Windows' ELSE 'Linux' END,
                       'licenseType', CASE WHEN v.i % 6 = 0 THEN 'Windows_Server' ELSE NULL END)
    FROM est_vms v,
         (VALUES ('arg-old', timezone('UTC', TIMESTAMP '2026-09-04 06:00')),
                 ('arg-latest', timezone('UTC', TIMESTAMP '2026-09-11 06:00'))) snap(snapshot_id, observed_at);

    INSERT INTO resource_snapshots
    SELECT 'arg-latest', timezone('UTC', TIMESTAMP '2026-09-11 06:00'),
           '/subscriptions/' || o.sub_id || '/resourcegroups/' || o.rg || '/providers/' || o.resource_type || '/' || o.name,
           o.name, o.resource_type, o.sub_id, 'Subscription ' || o.s, o.rg, o.region, '',
           CASE WHEN o.resource_type = 'microsoft.compute/disks' THEN 'Premium_LRS' ELSE 'Standard' END,
           'Succeeded',
           CASE WHEN o.resource_type = 'microsoft.compute/disks' AND o.i % 8 <> 0
                THEN '/subscriptions/' || o.sub_id || '/resourcegroups/' || o.rg
                     || '/providers/microsoft.compute/virtualmachines/vm-' || lpad((o.i % {VMS})::VARCHAR, 4, '0')
                ELSE '' END,
           CASE WHEN o.i % 3 = 0 THEN '{{"Owner":"team-' || (o.i % 7) || '"}}'
                WHEN o.i % 3 = 1 THEN '{{"CostCenter":"cc' || (o.i % 5) || '"}}' ELSE '{{}}' END,
           2 + o.i * 0.25, 'retail', NULL, NULL,
           CASE WHEN o.resource_type = 'microsoft.compute/disks' AND o.i % 8 = 0 THEN 'unattached_disk' END,
           CASE WHEN o.resource_type = 'microsoft.compute/disks' AND o.i % 8 = 0 THEN 'Disk is not attached.' END,
           CASE WHEN o.resource_type = 'microsoft.compute/disks' AND o.i % 8 = 0 THEN 1 + o.i * 0.5 END,
           json_object('location', o.region)
    FROM est_other o
    """,
    f"""
    INSERT INTO source_sync_state
    SELECT 'cost-' || t.cost_type || '-' || s, timezone('UTC', TIMESTAMP '2026-09-11 07:00'), t.cost_type, {_sub('s')}, 1
    FROM range(9) r(s), (VALUES ('ActualCost'), ('AmortizedCost')) t(cost_type);

    INSERT INTO cost_snapshots
    SELECT 'cost-' || t.cost_type || '-' || x.s, timezone('UTC', TIMESTAMP '2026-09-11 07:00'),
           DATE '2026-08-12', DATE '2026-09-10', t.cost_type, x.sub_id, lower(x.id),
           x.base + CASE WHEN t.cost_type = 'ActualCost' THEN 0.5 ELSE 0 END,
           CASE WHEN x.s = 8 THEN 'GBP' ELSE 'USD' END, 'CostManagement'
    FROM (SELECT arm_id AS id, s, sub_id, 30 + i * 0.75 AS base FROM est_vms
          UNION ALL
          SELECT '/subscriptions/' || sub_id || '/resourcegroups/' || rg || '/providers/' || resource_type || '/' || name,
                 s, sub_id, 3 + i * 0.125 FROM est_other) x,
         (VALUES ('ActualCost'), ('AmortizedCost')) t(cost_type)
    """,
    f"""
    CREATE TEMP TABLE est_manifests AS
    WITH months AS (
        SELECT DISTINCT CAST(date_trunc('month', day) AS DATE) AS month_start FROM est_days
    )
    SELECT 'm-' || s || '-' || strftime(m.month_start, '%Y%m') || '-final' AS manifest_id, s,
           {_sub('s')} AS sub_id, m.month_start AS period_start,
           least(last_day(m.month_start), {ANCHOR}) AS period_end
    FROM range(9) r(s), months m
    UNION ALL
    SELECT 'm-' || s || '-' || strftime(d.day, '%Y%m%d'), s, {_sub('s')},
           DATE '2026-08-01', d.day
    FROM range(9) r(s), est_days d
    WHERE d.day BETWEEN DATE '2026-08-03' AND DATE '2026-08-30' AND day(d.day) % 3 = 0;

    INSERT INTO focus_export_manifests (
        manifest_id, import_run_id, manifest_path, export_name, export_run_id,
        subscription_id, subscription_name, period_start, period_end, submitted_at,
        imported_at, status, data_version, row_count, byte_count, currency,
        billed_cost, effective_cost, message
    )
    SELECT manifest_id, 'run-' || manifest_id, 'focus/' || manifest_id || '/manifest.json',
           'focus-daily-' || s, 'export-' || manifest_id, sub_id, 'Subscription ' || s,
           period_start, period_end, NULL,
           timezone('UTC', CAST(period_end + 1 AS TIMESTAMP) + INTERVAL 2 HOUR),
           'imported', '1.0', 0, 0, CASE WHEN s = 8 THEN 'GBP' ELSE 'USD' END, 0, 0, ''
    FROM est_manifests
    """,
    """
    CREATE TEMP TABLE est_meters AS
    SELECT row_number() OVER (ORDER BY kind, i) AS meter_key, * FROM (
        SELECT 1 AS kind, v.i, v.s, v.sub_id, v.arm_id AS resource_id, upper(v.name) AS resource_name,
               'microsoft.compute/virtualmachines' AS resource_type, upper(v.rg) AS resource_group,
               v.region AS region_name,
               CASE WHEN v.i % 13 = 0 THEN 'virtual machines' ELSE 'Virtual Machines' END AS service_name,
               'Compute' AS service_category, 'Virtual Machines' AS meter_category,
               'meter-vm-' || v.sku_idx || '-' || v.region_idx AS meter_id,
               v.i % 5 = 0 AS committed,
               CASE WHEN v.i % 5 = 0 THEN '/providers/microsoft.capacity/reservationorders/ro-' || (v.i % 12) ELSE '' END AS cd_id,
               FALSE AS unused
        FROM est_vms v
        UNION ALL
        SELECT 2, v.i, v.s, v.sub_id, v.arm_id, upper(v.name), 'microsoft.compute/virtualmachines', upper(v.rg),
               v.region, 'Virtual Machines', 'Compute', 'Virtual Machines Licenses',
               'meter-lic-' || v.sku_idx, FALSE, '', FALSE
        FROM est_vms v WHERE v.i % 3 = 0
        UNION ALL
        SELECT 3, v.i, v.s, v.sub_id, v.arm_id || '/osdisk', upper(v.name) || '_OsDisk', 'microsoft.compute/disks',
               upper(v.rg), v.region, 'Storage', 'Storage', 'Storage', 'meter-disk-p10', FALSE, '', FALSE
        FROM est_vms v
        UNION ALL
        SELECT 4, o.i, o.s, o.sub_id,
               '/subscriptions/' || o.sub_id || '/resourceGroups/' || upper(o.rg) || '/providers/' || o.resource_type || '/' || o.name,
               o.name, o.resource_type, upper(o.rg), o.region,
               CASE WHEN o.resource_type = 'microsoft.compute/disks' THEN 'Storage' ELSE 'Virtual Network' END,
               CASE WHEN o.resource_type = 'microsoft.compute/disks' THEN 'Storage' ELSE 'Networking' END,
               CASE WHEN o.resource_type = 'microsoft.compute/disks' THEN 'Storage' ELSE 'Virtual Network' END,
               'meter-o-' || (o.i % 4), FALSE, '', FALSE
        FROM est_other o
        UNION ALL
        SELECT 5, s, s, printf('%08d-0000-4000-8000-%012d', s, s), '', '', '', '', 'westus3',
               'Virtual Machines', 'Compute', 'Virtual Machines', 'meter-vm-0-0', TRUE,
               '/providers/microsoft.capacity/reservationorders/ro-' || s, TRUE
        FROM range(9) r(s)
    )
    """,
    f"""
    INSERT INTO focus_cost_charges
    SELECT
        mf.manifest_id || ':' || mt.meter_key || ':' || strftime(d.day, '%Y%m%d'),
        mf.manifest_id,
        timezone('UTC', CAST(d.day AS TIMESTAMP)),
        timezone('UTC', CAST(d.day + 1 AS TIMESTAMP)),
        timezone('UTC', CAST(mf.period_start AS TIMESTAMP)),
        timezone('UTC', CAST(last_day(mf.period_start) + 1 AS TIMESTAMP)),
        CASE WHEN mt.committed THEN 0 ELSE h.amt END,
        CASE WHEN mt.committed THEN h.amt * 0.625 ELSE h.amt END,
        CASE WHEN mt.committed THEN 0 WHEN h.pattern = 2 THEN NULL ELSE h.amt END,
        CASE WHEN mt.committed THEN 0 WHEN h.pattern = 0 THEN h.amt * 1.25 WHEN h.pattern = 1 THEN 0 END,
        CASE WHEN mt.s = 8 THEN 'GBP' ELSE 'USD' END,
        'Usage', '', 'Usage-Based', '',
        CASE WHEN mt.committed THEN 'Committed' ELSE 'Standard' END,
        32, 'Hours', 32, 'Hours',
        CASE WHEN mt.committed THEN 0 WHEN h.pattern = 2 THEN h.amt / 32 END,
        CASE WHEN mt.committed THEN 0 WHEN h.pattern = 2 THEN NULL ELSE h.amt / 32 * 1.25 END,
        mt.cd_id,
        CASE WHEN mt.cd_id <> '' THEN 'RI ' || mt.cd_id ELSE '' END,
        CASE WHEN mt.cd_id <> '' THEN 'Usage' ELSE '' END,
        CASE WHEN mt.cd_id <> '' THEN 'Reservation' ELSE '' END,
        mt.service_category, mt.service_name, mt.resource_id, mt.resource_name, mt.resource_type,
        mt.resource_group, mt.sub_id, 'Subscription ' || mt.s, 'Microsoft', 'Microsoft',
        mt.region_name, 'sku', 'sku-price', mt.meter_id, 'meter', mt.meter_category, 'sub',
        '{{}}',
        CASE WHEN mt.cd_id <> ''
             THEN '{{"CommitmentDiscountStatus":"' || CASE WHEN mt.unused THEN 'Unused' ELSE 'Used' END || '"}}'
             ELSE '{{}}' END
    FROM est_manifests mf
    JOIN est_days d ON d.day BETWEEN mf.period_start AND mf.period_end
    JOIN est_meters mt ON mt.s = mf.s
    CROSS JOIN LATERAL (
        SELECT (64 + ((mt.meter_key * 7919 + (d.day - {FOCUS_START}) * 104729) % 65536)) / 64.0 AS amt,
               CASE WHEN (d.day - {FOCUS_START}) % 5 < 3 THEN mt.meter_key % 3
                    ELSE (mt.meter_key + 1 + (d.day - {FOCUS_START}) % 2) % 3 END AS pattern
    ) h
    """,
    """
    INSERT INTO price_sheet_current (meter_id, meter_name, service_family, product, sku_id,
        unit_of_measure, price_type, unit_price, base_price, market_price, currency, term, effective_date)
    SELECT 'meter-vm-' || s.k || '-' || r.k, 'vm meter', 'Compute', 'Virtual Machines', 'sku',
           CASE WHEN s.k % 2 = 0 THEN '1 Hour' ELSE '8 Hours' END, 'Consumption',
           (1 + s.k) * 0.25 * (1 + e.k) * CASE WHEN s.k % 2 = 0 THEN 1 ELSE 8 END, NULL, NULL, 'USD', '',
           strftime(DATE '2025-01-01' + CAST(e.k * 90 AS INTEGER), '%m/%d/%Y %H:%M:%S')
    FROM range(6) s(k), range(7) r(k), range(3) e(k);

    INSERT INTO price_sheet_current (meter_id, meter_name, service_family, product, sku_id,
        unit_of_measure, price_type, unit_price, base_price, market_price, currency, term, effective_date)
    SELECT 'noise-' || i, 'noise', 'Other', 'Product', 'sku',
           ['1 Hour','100 Hours','1/Month'][1 + i % 3], ['Consumption','Reservation'][1 + i % 2],
           i * 0.5, NULL, NULL, 'USD', '', strftime(DATE '2024-01-01' + CAST(i % 600 AS INTEGER), '%m/%d/%Y %H:%M:%S')
    FROM range(3000) t(i)
    """,
    f"""
    INSERT INTO telemetry_runs
    SELECT 'tel-' || src.code || '-' || d, src.source, 'schedule',
           timezone('UTC', CAST({ANCHOR} - CAST(d AS INTEGER) AS TIMESTAMP) + INTERVAL 4 HOUR),
           timezone('UTC', CAST({ANCHOR} - CAST(d AS INTEGER) AS TIMESTAMP) + INTERVAL 5 HOUR),
           CASE WHEN d % 10 = 3 THEN 'failed' ELSE 'succeeded' END, 0, ''
    FROM range({TELEMETRY_DAYS}) t(d), (VALUES ('am', 'azure_monitor'), ('lm', 'logicmonitor')) src(code, source);

    INSERT INTO telemetry_metric_summaries (
        run_id, observed_at, resource_id, source, metric, unit, window_start, window_end, sample_count,
        coverage_percent, average, p95, maximum, last_value, last_observed_at, aggregation_method, lineage_json)
    SELECT 'tel-am-' || r.d, r.obs, lower(v.arm_id), 'azure_monitor', m.metric, m.unit,
           r.obs - to_days(CASE WHEN r.d % 4 = 0 THEN 7 ELSE 14 END), r.obs, 336,
           80 + (v.i % 20), 10 + (v.i % 40) * 0.5, 5 + ((v.i * 7 + r.d) % 90) * 0.5, 99, 12, r.obs, 'PT1H', '{{}}'
    FROM (SELECT d, timezone('UTC', CAST({ANCHOR} - CAST(d AS INTEGER) AS TIMESTAMP) + INTERVAL 5 HOUR) AS obs
          FROM range({TELEMETRY_DAYS}) t(d)) r,
         est_vms v,
         (VALUES ('Percentage CPU', 'Percent'), ('Available Memory Bytes', 'Bytes'),
                 ('Network In Total', 'Bytes'), ('Network Out Total', 'Bytes')) m(metric, unit)
    WHERE v.i % 29 <> 0;

    INSERT INTO telemetry_metric_summaries (
        run_id, observed_at, resource_id, source, metric, unit, window_start, window_end, sample_count,
        coverage_percent, average, p95, maximum, last_value, last_observed_at, aggregation_method, lineage_json)
    SELECT 'tel-lm-' || r.d, r.obs, lower(v.arm_id), 'logicmonitor', 'percentage cpu', 'Percent',
           r.obs - to_days(30), r.obs, 720, 75, 15, 7 + ((v.i + r.d) % 50) * 0.5, 99, 20, r.obs, 'PT5M', '{{}}'
    FROM (SELECT d, timezone('UTC', CAST({ANCHOR} - CAST(d AS INTEGER) AS TIMESTAMP) + INTERVAL 5 HOUR) AS obs
          FROM range({TELEMETRY_DAYS}) t(d)) r,
         est_vms v
    WHERE v.i % 5 = 1;

    INSERT INTO telemetry_metric_summaries (
        run_id, observed_at, resource_id, source, metric, unit, window_start, window_end, sample_count,
        coverage_percent, average, p95, maximum, last_value, last_observed_at, aggregation_method, lineage_json)
    SELECT 'tel-am-' || r.d, r.obs,
           '/subscriptions/' || o.sub_id || '/resourcegroups/' || o.rg || '/providers/' || o.resource_type || '/' || o.name,
           'azure_monitor', m.metric, 'CountPerSecond', r.obs - to_days(30), r.obs, 720, 96,
           1, 2, 5, 1, r.obs, 'PT1H', '{{"metricScope":"disk"}}'
    FROM (SELECT d, timezone('UTC', CAST({ANCHOR} - CAST(d AS INTEGER) AS TIMESTAMP) + INTERVAL 5 HOUR) AS obs
          FROM range({TELEMETRY_DAYS}) t(d)) r,
         est_other o,
         (VALUES ('Disk Read Operations/Sec'), ('Disk Write Operations/Sec'),
                 ('Disk Read Bytes/sec'), ('Disk Write Bytes/sec')) m(metric)
    WHERE o.resource_type = 'microsoft.compute/disks' AND o.i % 8 <> 0
    """,
    f"""
    INSERT INTO rightsizing_recommendation_snapshots (
        run_id, computed_at, resource_id, resource_name, subscription_id, subscription_name,
        resource_group, region, kind, status, current_sku, target_sku, evidence_window_days,
        coverage_flag, telemetry_source, cpu_p95, cpu_maximum, memory_p95, network_in_p95,
        network_out_p95, metric_coverage_percent, estimated_monthly_saving, currency,
        value_source, reason, evidence_json, method_version)
    SELECT 'rs-' || d, timezone('UTC', CAST({ANCHOR} - CAST(d AS INTEGER) AS TIMESTAMP) + INTERVAL 6 HOUR),
           lower(v.arm_id), v.name, v.sub_id, 'Subscription ' || v.s, v.rg, v.region,
           CASE WHEN v.i % 4 = 0 THEN 'downsize' WHEN v.i % 7 = 0 THEN 'rightsizing_review' ELSE 'none' END,
           'assessed', v.sku, CASE WHEN v.i % 4 = 0 THEN 'Standard_D2s_v5' ELSE '' END, 30, 'covered',
           'azure_monitor', CASE WHEN v.i % 31 = 0 THEN NULL ELSE 5 + v.i * 0.125 END, 90, 40, 1, 1,
           CASE WHEN v.i % 31 = 0 THEN NULL ELSE 92 END,
           CASE WHEN v.i % 4 = 0 THEN 20 + v.i * 0.5 END, 'USD', 'retail', 'Reason ' || v.i, '{{}}', 'rs-2'
    FROM range(5) t(d), est_vms v
    WHERE v.i % 9 <> 0
    """,
    f"""
    INSERT INTO source_sync_state VALUES
      ('adv-1', timezone('UTC', TIMESTAMP '2026-09-10 03:00'), 'AzureAdvisor', 'configured-subscriptions', 1),
      ('adv-0', timezone('UTC', TIMESTAMP '2026-09-11 03:00'), 'AzureAdvisor', 'configured-subscriptions', 1),
      ('rules-1', timezone('UTC', TIMESTAMP '2026-09-10 03:00'), 'FluxIntelligence', 'configured-subscriptions', 1),
      ('rules-0', timezone('UTC', TIMESTAMP '2026-09-11 03:00'), 'FluxIntelligence', 'configured-subscriptions', 1);

    INSERT INTO advisor_recommendation_snapshots (
        snapshot_id, observed_at, recommendation_id, resource_id, subscription_id, subscription_name,
        resource_type, category, impact, problem, solution, savings_amount, savings_currency, raw_json,
        annual_savings_amount, recommendation_type_id, current_sku, recommended_sku, last_updated, learn_more_link)
    SELECT snap.snapshot_id, snap.observed_at, 'adv-' || j,
           CASE WHEN j < {VMS} THEN (SELECT arm_id FROM est_vms WHERE i = j)
                ELSE (SELECT '/subscriptions/' || sub_id || '/resourcegroups/' || rg || '/providers/' || resource_type || '/' || name
                      FROM est_other WHERE i = j - {VMS}) END,
           {_sub('j % 9')}, 'Subscription ' || (j % 9),
           CASE WHEN j < {VMS} THEN 'microsoft.compute/virtualmachines' ELSE 'microsoft.compute/disks' END,
           ['Cost','HighAvailability','Security','Performance','OperationalExcellence'][1 + j % 5],
           ['High','Medium','Low'][1 + j % 3],
           CASE WHEN j >= {VMS} AND (j - {VMS}) % 40 = 0 THEN 'Unattached disk detected' ELSE 'Problem ' || j END,
           'Solution ' || j,
           CASE WHEN j % 5 = 0 THEN 4 + j * 0.25 END, 'USD',
           CASE WHEN j % 13 = 0 THEN '{{"_fluxActionContext":"scope ' || j || '"}}' ELSE '{{}}' END,
           CASE WHEN j % 5 = 0 THEN (4 + j * 0.25) * 12 END,
           'type-' || (j % 12), '', '', timezone('UTC', TIMESTAMP '2026-09-01'), 'https://learn.example/advisor'
    FROM range(880) r(j),
         (VALUES ('adv-1', timezone('UTC', TIMESTAMP '2026-09-10 03:00')),
                 ('adv-0', timezone('UTC', TIMESTAMP '2026-09-11 03:00'))) snap(snapshot_id, observed_at)
    """,
    f"""
    INSERT INTO rule_opportunity_snapshots
    SELECT snap.snapshot_id, snap.observed_at, 'finding-' || f.j, f.rule_id, 'flux_intelligence',
           f.resource_id, '', f.sub_id, 'Subscription', f.resource_type, 'rg', 'westus3',
           CASE WHEN f.j % 19 = 0 THEN 'Governance' ELSE 'Cost' END,
           ['High','Medium','Low'][1 + f.j % 3], ['High','Medium','Review'][1 + f.j % 3],
           'Finding ' || f.j, 'Reason for ' || f.rule_id, '{{}}',
           CASE WHEN f.j % 4 <> 0 THEN 2 + f.j * 0.5 END, 'USD', 'rules-3'
    FROM (
        SELECT o.i AS j,
               ['unattached_disk','storage_tier_review','public_ip_unattached','unused_network_interface',
                'aged_snapshot','empty_availability_set','basic_public_ip_retired','orphaned_network_security_group'][1 + o.i % 8] AS rule_id,
               '/subscriptions/' || o.sub_id || '/resourcegroups/' || o.rg || '/providers/' || o.resource_type || '/' || o.name AS resource_id,
               o.sub_id, o.resource_type
        FROM est_other o
        UNION ALL
        SELECT {OTHER_RESOURCES} + v.i,
               CASE WHEN v.i % 2 = 0 THEN 'stopped_allocated_vm' ELSE 'oversized_vm' END,
               lower(v.arm_id), v.sub_id, 'microsoft.compute/virtualmachines'
        FROM est_vms v WHERE v.i < 220
    ) f,
    (VALUES ('rules-1', timezone('UTC', TIMESTAMP '2026-09-10 03:00')),
            ('rules-0', timezone('UTC', TIMESTAMP '2026-09-11 03:00'))) snap(snapshot_id, observed_at)
    """,
    f"""
    CREATE TEMP TABLE est_families AS
    SELECT row_number() OVER (ORDER BY resource_id, family) AS k, resource_id, family FROM (
        SELECT DISTINCT resource_id,
               CASE rule_id WHEN 'stopped_allocated_vm' THEN 'compute_shutdown' ELSE rule_id END AS family
        FROM rule_opportunity_snapshots WHERE snapshot_id = 'rules-0'
        UNION
        SELECT DISTINCT resource_id,
               CASE WHEN lower(problem || ' ' || solution) LIKE '%unattached%disk%' THEN 'unattached_disk'
                    ELSE 'advisor_' || lower(replace(category, ' ', '_')) END
        FROM advisor_recommendation_snapshots WHERE snapshot_id = 'adv-0'
    );

    INSERT INTO opportunity_confidence_snapshots
    SELECT 'conf-' || d, timezone('UTC', CAST({ANCHOR} - CAST(d AS INTEGER) AS TIMESTAMP) + INTERVAL 8 HOUR),
           f.resource_id, f.family,
           timezone('UTC', TIMESTAMP '2026-06-01') + to_days(CAST(f.k % 90 AS INTEGER)),
           timezone('UTC', CAST({ANCHOR} - CAST(d AS INTEGER) AS TIMESTAMP)),
           10 - d, FALSE, (f.k % 997) / 1024.0, ['High','Medium','Review'][1 + f.k % 3],
           CASE f.k % 3 WHEN 0 THEN '{{"telemetryStatus":"covered"}}'
                        WHEN 1 THEN '{{"telemetryStatus":"missing"}}' ELSE '{{}}' END,
           'conf-3'
    FROM range(3) t(d), est_families f;

    INSERT INTO opportunity_valuation_snapshots_v2 (
        snapshot_id, computed_at, resource_id, opportunity_type, source, valuation_status,
        monthly_gross, monthly_risk_adjusted, currency, value_source, valuation_basis,
        cost_snapshot_id, cost_type, cost_period_start, cost_period_end, confidence, method_version,
        current_monthly_cost, target_monthly_cost, current_cost_basis, target_price_basis,
        target_price_snapshot_id, target_price_status, target_hourly_price, target_hours_per_month,
        target_meter_id, target_meter_name, target_product_name, target_price_effective_start,
        current_sku, target_sku, price_region, operating_system, license_model)
    SELECT 'val-' || d, timezone('UTC', CAST({ANCHOR} - CAST(d AS INTEGER) AS TIMESTAMP) + INTERVAL 9 HOUR),
           f.resource_id, f.family, 'flux',
           CASE WHEN f.k % 5 < 3 THEN 'valued' ELSE 'not_valued' END,
           CASE WHEN f.k % 5 < 3 THEN 5 + f.k * 0.5 + d END,
           CASE WHEN f.k % 5 < 3 THEN (5 + f.k * 0.5 + d) * 0.75 END,
           'USD', CASE WHEN f.k % 4 = 0 THEN 'cost_minus_retail_target' ELSE 'actual_cost' END,
           'basis', 'cost-ActualCost-0', 'ActualCost', DATE '2026-08-12', DATE '2026-09-10', 0.75, 'val-5',
           100 + f.k * 0.25, 60 + f.k * 0.125, 'actual', 'retail', 'retail-1', 'matched', 0.125, 730,
           'm', 'meter', 'product', timezone('UTC', TIMESTAMP '2026-01-01'),
           'Standard_D4s_v5', 'Standard_D2s_v5', 'westus3', 'linux', 'linux'
    FROM range(3) t(d), est_families f
    """,
]


def build_estate(database: FluxDatabase) -> None:
    database.init()
    with database.connect() as db:
        db.execute("SET threads = 4")
        for statement in ESTATE_SQL:
            db.execute(statement)
    database.refresh_current_views()
    with database.connect() as db:
        db.execute("CHECKPOINT")


class _RecordingConnection:
    def __init__(self, inner: Any, statements: list[str]):
        self._inner = inner
        self._statements = statements

    def execute(self, sql: str, *args: Any) -> Any:
        self._statements.append(str(sql))
        return self._inner.execute(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@contextmanager
def recorded_analytical_queries() -> Iterator[list[str]]:
    """Record every statement sent over an analytical DuckDB connection."""
    statements: list[str] = []
    original = FluxDatabase._open_connection

    def recording(self: FluxDatabase, read_only: bool = False, path: Path | None = None):
        generator = original(self, read_only=read_only, path=path)
        connection = next(generator)
        try:
            yield _RecordingConnection(connection, statements)
        finally:
            generator.close()

    with mock.patch.object(FluxDatabase, "_open_connection", recording):
        yield statements


def comparable(payload: dict[str, Any]) -> dict[str, Any]:
    """Opportunity payload with SQL-unordered lists put in a stable order.

    corroboratedSources is split from string_agg(DISTINCT source, ',') with no
    ORDER BY, so its order was never defined: each of the fourteen legacy
    queries let its own plan decide it. Consumers treat it as a set (source
    filters and summaries match with LIKE); compare it as one.
    """
    result = dict(payload)
    for key in ("items", "data", "topOpportunities", "retirementCandidates"):
        if isinstance(result.get(key), list):
            result[key] = [
                {**item, "corroboratedSources": sorted(item["corroboratedSources"])}
                if "corroboratedSources" in item
                else item
                for item in result[key]
            ]
    return result


@contextmanager
def legacy_opportunity_path() -> Iterator[None]:
    """Run opportunities() exactly as before: the CTE chain on every read."""
    with mock.patch.object(
        FluxDatabase,
        "_materialize_opportunity_rows",
        staticmethod(lambda db, base: base),
    ):
        yield


def legacy_focus_probe(db: Any, window_days: int) -> tuple[str, int, tuple[Any, Any]] | None:
    """The four probes focus_analytics_report issued before the merge."""
    available = db.execute("SELECT count(*) FROM focus_cost_current").fetchone()
    if not available or not available[0]:
        return None
    leading = db.execute(
        """
        SELECT NULLIF(billing_currency, ''), sum(effective_cost)
        FROM focus_cost_current
        GROUP BY NULLIF(billing_currency, '')
        ORDER BY sum(effective_cost) DESC
        LIMIT 1
        """
    ).fetchone()
    distinct = db.execute(
        "SELECT count(DISTINCT NULLIF(billing_currency, '')) FROM focus_cost_current"
    ).fetchone()[0]
    majority = (leading[0] if leading else "") or ""
    period = db.execute(
        """
        SELECT max(charge_period_start) - INTERVAL {days} DAY,
               max(charge_period_start)
        FROM focus_cost_current
        WHERE (? = '' OR billing_currency = ?)
        """.format(days=int(window_days)),
        [majority, majority],
    ).fetchone()
    return majority, int(distinct), (period[0], period[1])


def insert_charge(db: Any, charge_id: str, when: datetime, currency: str, effective: float) -> None:
    db.execute(
        """
        INSERT OR IGNORE INTO focus_export_manifests (
            manifest_id, import_run_id, manifest_path, export_name, export_run_id,
            subscription_id, subscription_name, period_start, period_end, imported_at,
            status, data_version
        ) VALUES ('m1', 'run-1', 'focus/m1/manifest.json', 'focus-test', 'run-1',
            'sub-1', 'prod-sub', DATE '2000-01-01', DATE '2999-12-31', now(), 'imported', '1.0')
        """
    )
    db.execute(
        """
        INSERT INTO focus_cost_charges (
            charge_id, manifest_id, charge_period_start, billed_cost, effective_cost,
            billing_currency, charge_category, charge_class, charge_frequency,
            charge_description, pricing_category, consumed_unit, pricing_unit,
            commitment_discount_id, commitment_discount_name,
            commitment_discount_category, commitment_discount_type, service_category,
            service_name, resource_id, resource_name, resource_type, resource_group,
            subscription_id, subscription_name, provider_name, publisher_name,
            region_name, sku_id, sku_price_id, meter_id, meter_name, meter_category,
            meter_subcategory, tags_json, raw_json
        ) VALUES (?, 'm1', ?, ?, ?, ?, 'Usage', '', 'Usage-Based', '', 'Standard',
            'Hours', 'Hours', '', '', '', '', 'Compute', 'Virtual Machines', 'rid',
            'res', 'type', 'rg', 'sub-1', 'prod-sub', 'Microsoft', 'Microsoft',
            'westus3', 'sku', 'price', 'meter', 'meter', 'cat', 'sub', '{}', '{}')
        """,
        [charge_id, when, effective, effective, currency],
    )


class ReportPerformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = TemporaryDirectory()
        root = Path(cls.temp.name)
        cls.mutable = root / "estate.duckdb"
        build_estate(FluxDatabase(cls.mutable))
        cls.snapshot = root / "snapshot-v1.duckdb"
        shutil.copy2(cls.mutable, cls.snapshot)
        cls.snapshot_v2 = root / "snapshot-v2.duckdb"
        shutil.copy2(cls.mutable, cls.snapshot_v2)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temp.cleanup()

    def snapshot_database(self) -> FluxDatabase:
        database = FluxDatabase(self.mutable, require_snapshot_for_reads=True)
        database.attach_read_snapshot(self.snapshot)
        return database

    # -- right-sizing plan -------------------------------------------------

    def test_estate_exercises_the_evidence_branches(self):
        board = self.snapshot_database().rightsizing_plan_board()
        vms = board["vms"]
        self.assertEqual(len(vms), VMS)
        sources = {vm["baselineSource"] for vm in vms if vm["baselineSource"]}
        self.assertTrue(
            {"list", "contracted", "derived_contracted", "price_sheet_on_demand"} <= sources,
            sources,
        )
        # The GBP subscription is the minority currency: its VMs get no
        # observed FOCUS cost, everyone else is priced in USD.
        self.assertTrue(any(vm["observedMonthlyListCost"] is None for vm in vms))
        self.assertEqual(
            {vm["costCurrency"] for vm in vms if vm["costCurrency"]}, {"USD"}
        )
        self.assertTrue(any(vm["noData"] for vm in vms))
        self.assertTrue(any(vm["telemetrySource"] == "logicmonitor" for vm in vms))

    def test_plan_evidence_matches_the_unnarrowed_query(self):
        database = self.snapshot_database()
        with recorded_analytical_queries() as statements:
            database.rightsizing_plan_board()
        evidence = [sql for sql in statements if PLAN_EVIDENCE_MARKER in sql]
        self.assertEqual(len(evidence), 1)
        self.assertNotIn("SELECT cost.*", evidence[0])
        legacy_sql, replaced = re.subn(
            r"focus_vm_charges AS \((?:.|\n)*?FROM focus_cost_charges AS cost",
            "focus_vm_charges AS (\n SELECT cost.*\n FROM focus_cost_charges AS cost",
            evidence[0],
        )
        self.assertEqual(replaced, 1)
        with database.connect(read_only=True) as db:
            legacy_rows = db.execute(legacy_sql).fetchall()
        self.assertEqual(len(legacy_rows), VMS)
        self.assertEqual(database._plan_vms_cache[1], legacy_rows)

    def test_snapshot_plan_board_queries_once_then_never_until_a_swap(self):
        database = self.snapshot_database()
        with recorded_analytical_queries() as cold:
            first = database.rightsizing_plan_board()
        # No fingerprint probe in snapshot mode: the evidence build is the
        # only analytical statement on a cold open.
        self.assertEqual(len(cold), 1)
        self.assertIn(PLAN_EVIDENCE_MARKER, cold[0])
        with recorded_analytical_queries() as warm:
            second = database.rightsizing_plan_board()
        self.assertEqual(warm, [])
        self.assertEqual(first["vms"], second["vms"])
        database.attach_read_snapshot(self.snapshot_v2)
        with recorded_analytical_queries() as swapped:
            third = database.rightsizing_plan_board()
        self.assertEqual(len(swapped), 1)
        self.assertEqual(first["vms"], third["vms"])

    def test_concurrent_cold_builds_run_the_evidence_query_once(self):
        database = self.snapshot_database()
        fingerprint = database._plan_evidence_fingerprint()
        barrier = threading.Barrier(4)
        results: list[Any] = []
        errors: list[BaseException] = []

        def build() -> None:
            try:
                barrier.wait()
                results.append(database._plan_evidence_rows(fingerprint))
            except BaseException as error:  # noqa: BLE001 - surfaced below
                errors.append(error)

        with recorded_analytical_queries() as statements:
            threads = [threading.Thread(target=build) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(statements), 1)
        self.assertEqual(len(results), 4)
        self.assertTrue(all(rows is results[0] for rows in results))

    def test_direct_mode_fingerprint_still_tracks_new_data(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "direct.duckdb"
            shutil.copy2(self.mutable, path)
            database = FluxDatabase(path)
            database.rightsizing_plan_board()
            fingerprint = database._plan_vms_cache[0]
            with database.connect() as db:
                db.execute(
                    """
                    INSERT INTO telemetry_runs VALUES ('tel-am-new', 'azure_monitor',
                        'schedule', now(), now(), 'succeeded', 0, '')
                    """
                )
                db.execute(
                    """
                    INSERT INTO telemetry_metric_summaries (
                        run_id, observed_at, resource_id, source, metric, unit,
                        window_start, window_end, sample_count, coverage_percent,
                        average, p95, maximum, last_value, last_observed_at,
                        aggregation_method, lineage_json)
                    SELECT 'tel-am-new', now(), lower(resource_id), 'azure_monitor',
                        'Percentage CPU', 'Percent', now() - INTERVAL 20 DAY, now(),
                        480, 100, 1, 1.5, 2, 1, now(), 'PT1H', '{}'
                    FROM resources_current
                    WHERE lower(resource_type) = 'microsoft.compute/virtualmachines'
                    """
                )
            with recorded_analytical_queries() as statements:
                board = database.rightsizing_plan_board()
            self.assertNotEqual(database._plan_vms_cache[0], fingerprint)
            self.assertEqual(
                sum(PLAN_EVIDENCE_MARKER in sql for sql in statements), 1
            )
            self.assertTrue(all(vm["cpuP95"] is not None for vm in board["vms"]))

    # -- opportunities and the workload report -----------------------------

    OPPORTUNITY_QUERIES = (
        {},
        {"include_governance": True, "sort": "valuation", "limit": 50_000},
        {"search": "vm-0", "sort": "savings", "direction": "asc", "limit": 40, "offset": 10},
        {"actionability": "actionable_now", "sort": "confidence", "limit": 60},
        {"source": "azure_advisor", "sort": "cost", "limit": 30},
        {"kind": "flux_unattached_disk", "include_governance": True, "limit": 500},
    )

    def test_opportunities_derive_the_pipeline_once_with_identical_results(self):
        database = self.snapshot_database()
        for query in self.OPPORTUNITY_QUERIES:
            with self.subTest(query=query):
                today = date.today()
                with recorded_analytical_queries() as statements:
                    optimized = database.opportunities(**query)
                with legacy_opportunity_path(), recorded_analytical_queries() as legacy_statements:
                    legacy = database.opportunities(**query)
                if date.today() != today:
                    self.skipTest("age in days rolled over mid-comparison")
                self.assertEqual(
                    sum(OPPORTUNITY_CHAIN_MARKER in sql for sql in statements), 1
                )
                self.assertEqual(
                    sum(OPPORTUNITY_CHAIN_MARKER in sql for sql in legacy_statements), 14
                )
                self.assertEqual(comparable(optimized), comparable(legacy))
        everything = database.opportunities(include_governance=True, limit=50_000)
        self.assertGreater(everything["total"], 1000)
        # The single evaluation carries the monthly cost basis end to end:
        # actualMonthlyCost is the month-to-date ActualCost normalized to a
        # calendar-month run rate, with the raw amount and its window beside it.
        priced = [item for item in everything["items"] if item["mtdActualCost"] is not None]
        self.assertGreater(len(priced), 1000)
        for item in priced:
            self.assertEqual(
                item["actualMonthlyCost"],
                monthly_run_rate(
                    item["mtdActualCost"],
                    date.fromisoformat(item["mtdPeriodStart"]),
                    date.fromisoformat(item["mtdPeriodEnd"]),
                ),
            )
            self.assertNotEqual(item["actualMonthlyCost"], item["mtdActualCost"])
            self.assertIn("run rate", item["actualMonthlyCostBasis"])

    def test_workload_report_matches_the_legacy_path(self):
        database = self.snapshot_database()
        today = date.today()
        optimized = database.workload_report()
        with legacy_opportunity_path():
            legacy = database.workload_report()
        if date.today() != today:
            self.skipTest("age in days rolled over mid-comparison")
        self.assertEqual(comparable(optimized), comparable(legacy))
        self.assertEqual(len(optimized["topOpportunities"]), 25)
        self.assertGreater(len(optimized["retirementCandidates"]), 100)
        self.assertTrue(
            any(item["ownershipReady"] for item in optimized["retirementCandidates"])
        )
        self.assertTrue(
            any(not item["ownershipReady"] for item in optimized["retirementCandidates"])
        )

    # -- FOCUS analytics -----------------------------------------------------

    def test_focus_probe_matches_the_four_legacy_probes_on_the_estate(self):
        database = self.snapshot_database()
        with database.connect(read_only=True) as db:
            for window_days in (7, 30):
                self.assertEqual(
                    FluxDatabase._focus_charge_probe(db, window_days),
                    legacy_focus_probe(db, window_days),
                )
        with recorded_analytical_queries() as statements:
            report = database.focus_analytics_report()
        self.assertTrue(report["available"])
        self.assertEqual(report["currency"], "USD")
        self.assertEqual(report["currencyCount"], 2)
        # Previously nine statements, four of them full-history scans.
        self.assertEqual(len(statements), 6)
        unwindowed = [sql for sql in statements if "charge_period_start >= ?" not in sql]
        self.assertEqual(len(unwindowed), 1)

    def test_focus_probe_matches_legacy_on_currency_edge_cases(self):
        september = datetime(2026, 9, 10, 18, tzinfo=timezone.utc)
        august = datetime(2026, 8, 20, 6, tzinfo=timezone.utc)
        scenarios = {
            "no charges": [],
            "blank currency leads": [
                ("a", august, "", 500.0), ("b", september, "USD", 100.0),
                ("c", august, "EUR", 50.0),
            ],
            "majority anchors on its own latest charge": [
                ("a", august, "USD", 900.0), ("b", september, "", 10.0),
                ("c", september, "GBP", 20.0),
            ],
            "single blank currency": [("a", september, "", 12.5)],
        }
        for name, charges in scenarios.items():
            with self.subTest(scenario=name), TemporaryDirectory() as temp:
                database = FluxDatabase(Path(temp) / "probe.duckdb")
                database.init()
                with database.connect() as db:
                    for charge_id, when, currency, effective in charges:
                        insert_charge(db, charge_id, when, currency, effective)
                with database.connect(read_only=True) as db:
                    self.assertEqual(
                        FluxDatabase._focus_charge_probe(db, 30),
                        legacy_focus_probe(db, 30),
                    )
                report = database.focus_analytics_report()
                self.assertEqual(report["available"], bool(charges))

    # -- opt-in benchmark ----------------------------------------------------

    @unittest.skipUnless(
        os.getenv("FLUX_PERF_BENCHMARK"), "set FLUX_PERF_BENCHMARK=1 to time legacy vs new"
    )
    def test_benchmark_legacy_and_optimized_paths(self):
        database = self.snapshot_database()

        def timed(function: Any) -> float:
            started = time.perf_counter()
            function()
            return time.perf_counter() - started

        with recorded_analytical_queries() as statements:
            database.rightsizing_plan_board()
        evidence = next(sql for sql in statements if PLAN_EVIDENCE_MARKER in sql)
        legacy_sql = re.sub(
            r"focus_vm_charges AS \((?:.|\n)*?FROM focus_cost_charges AS cost",
            "focus_vm_charges AS (\n SELECT cost.*\n FROM focus_cost_charges AS cost",
            evidence,
        )

        def run(sql: str) -> None:
            with database.connect(read_only=True) as db:
                db.execute(sql).fetchall()

        def legacy_focus() -> None:
            with database.connect(read_only=True) as db:
                legacy_focus_probe(db, 30)

        def optimized_focus() -> None:
            with database.connect(read_only=True) as db:
                FluxDatabase._focus_charge_probe(db, 30)

        def legacy_workload() -> None:
            with legacy_opportunity_path():
                database.workload_report()

        rows = [
            ("plan evidence query", timed(lambda: run(legacy_sql)), timed(lambda: run(evidence))),
            ("workload report", timed(legacy_workload), timed(database.workload_report)),
            ("FOCUS currency/window probe", timed(legacy_focus), timed(optimized_focus)),
        ]
        for label, legacy, optimized in rows:
            print(f"\n{label:<30} legacy {legacy * 1000:8.1f} ms  optimized {optimized * 1000:8.1f} ms")


if __name__ == "__main__":
    unittest.main()
