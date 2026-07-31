# API Coverage Analysis — TSX / Canadian Equity Support

Audit of `_gather_structured_data()` data sources for Canadian tickers
(e.g., CNQ, SU, TD, BNS, CNR on TSX; smaller names on TSXV).
Date: 2026-06-10. Live-verified items are marked ✅; items based on provider
documentation (no API key available in this environment) are marked ⚠️ and
carry TODOs in code.

## Summary Table

| Source        | TSX coverage | Canadian ticker format | Notes |
|---------------|--------------|------------------------|-------|
| Finnhub       | ⚠️ Partial   | `CNQ.TO` (TSX), `XYZ.V` (TSXV) | Quote/profile work on free tier for international symbols; fundamentals (`financials-reported`, `metric`) and candles are US-centric on the free tier and may return empty. Graceful empty handling already exists. |
| FMP           | ⚠️ Partial   | `CNQ.TO` (dot suffix, NOT slash) | FMP uses the `.TO` suffix in the path, e.g. `/income-statement/CNQ.TO`. Free tier has historically restricted non-US exchanges; expect error dicts on free plans. |
| Alpha Vantage | ⚠️ Yes       | `CNQ.TRT` (TSX), `XYZ.TRV` (TSXV) | AV uses its own Toronto suffixes (`.TRT`/`.TRV`), not `.TO`. `OVERVIEW`/`INCOME_STATEMENT` coverage for non-US listings is sparse; `GLOBAL_QUOTE` generally works. |
| Polygon.io    | ❌ No        | n/a | Polygon stocks API covers US exchanges only (`locale=us`). A plain `CNQ` query returns the **NYSE cross-listing**, and a plain `CNR` query returns **Core Natural Resources (US)**, not CN Rail — a silent wrong-company hazard. Polygon is therefore **skipped** for Canadian tickers. |
| SEC EDGAR     | ✅ Partial (cross-listed only) | US cross-listing ticker | Not applicable for TSX-only issuers (SEDAR+ is the Canadian system). However, large-cap TSX names that are NYSE cross-listed are foreign private issuers and file **40-F / 20-F / 6-K** with the SEC. Live-verified: `CNQ`, `TD`, `BNS`, `SU` resolve to the Canadian issuer in `company_tickers.json`. **Hazard verified:** `CNR` resolves to Core Natural Resources (CIK 1710366); CN Rail is `CNI` (CIK 16868). |
| SEDAR+        | ❌ No public REST API | n/a | sedarplus.ca is a JS application without a documented public API. `tools/sedar_data.py` tries SEC EDGAR foreign-private-issuer forms first, then falls back to returning a SEDAR+ search URL (no scrape — see TODO in code). |
| OpenFIGI      | ✅ Yes       | Plain ticker + `exchCode` `CT` (TSX), `CV` (TSXV), `CN` (Canada composite) | OpenFIGI covers Canadian securities. The existing `get_figi_mapping()` already accepts an `exch_code` parameter; `detect_exchange()` supplies it. |
| NewsAPI       | ✅ Yes       | n/a (domain filter) | Canadian outlets reachable via the `domains` parameter: `theglobeandmail.com`, `financialpost.com`, `bnnbloomberg.ca`. Added for Canadian tickers. |
| Bank of Canada Valet | ✅ Live-verified | n/a | Free, keyless. `V39079` (target overnight rate) and `FXUSDCAD`/`FXEURCAD`/`FXGBPCAD` confirmed returning data. |
| Statistics Canada WDS | ✅ Live-verified | n/a | Free, keyless REST API (`/t1/wds/rest/`). Vectors confirmed: `v41690973` CPI all-items (table 18-10-0004-01), `v2062815` unemployment rate (current LFS table 14-10-0287-01, successor of 14-10-0017-01), `v62305752` GDP at market prices, chained 2017 $, SAAR (table 36-10-0104-01). |

## Key Design Decisions

1. **Ticker normalization is centralized** in `tools/ticker_utils.py::detect_exchange()`.
   Each API gets its own format: Finnhub/FMP `.TO`/`.V`, Alpha Vantage `.TRT`/`.TRV`,
   Polygon `None` (skipped), OpenFIGI plain ticker + exchange code.

2. **Plain-ticker ambiguity** (`TD`, `CNQ`, `SU` are also NYSE tickers): a plain ticker
   is resolved via Polygon/Finnhub lookup first (US listing wins — full data coverage),
   then a curated known-Canadian fallback, then a `.TO` probe. The `CNR`/`CNI` collision
   shows why no plain ticker is ever assumed Canadian without a suffix or lookup.

3. **SEC EDGAR is replaced, not removed**, for Canadian tickers: `get_sedar_recent_filings()`
   first checks EDGAR for 40-F/20-F/6-K (works for all the large caps named in scope),
   and only then falls back to a SEDAR+ pointer. XBRL `us-gaap` concept lookups
   (`sec_sbc`, `sec_revenue`, …) are skipped for Canadian tickers — 40-F filers report
   under IFRS and the us-gaap concepts mostly 404.

4. **Macro enrichment**: Canadian runs add `boc_snapshot` (policy rate + CAD FX) and
   `statcan_snapshot` (CPI, unemployment, GDP) to the structured data block, feeding
   the fundamental-financials and risk-analyst sections.
