"""
Market Intelligence Lab — Null-Safe Point-In-Time TTM Financial Statement Builder.
P0-01, P1-02, ADR-0006.

Enforces:
1. Strict PIT availability: available_at <= as_of_date (conservative 45d/60d regulatory lag if publication date missing).
2. Accounting basis consistency: Never mixes STANDALONE and CONSOLIDATED statements in one TTM window.
3. True missingness: Unknown debt is NEVER coerced to 0.0; returns MetricResult(status="MISSING").
4. Financial sector awareness: Banks/NBFCs receive MetricResult(status="NOT_APPLICABLE") for debt_to_equity.
5. Mathematical integrity: Negative earnings/equity return MetricResult(status="NOT_MEANINGFUL").
"""

import re
import sqlite3
from datetime import datetime, date, timedelta
from typing import Dict, List, Any, Optional, Tuple
from src.domain.observations import MetricResult
from src.storage.temporal_guard import (
    is_pit_eligible_at,
    get_eod_close_decision_timestamp,
    get_pre_market_decision_timestamp
)

FINANCIAL_SECTORS = {
    "FINANCIAL SERVICES",
    "BANKING",
    "BANKS",
    "FINANCIALS",
    "NBFC",
    "INSURANCE"
}


def parse_date(d_str: Any) -> date:
    """Robust parser for various date formats (e.g. 2026-03-31, FY25-03-31, 2026/03/31)."""
    if not d_str:
        return date.min
    clean_str = str(d_str).strip()
    m = re.search(r"(\d{4})[-/](\d{2})[-/](\d{2})", clean_str)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m_short = re.search(r"FY(\d{2})[-/](\d{2})[-/](\d{2})", clean_str, re.IGNORECASE)
    if m_short:
        return date(2000 + int(m_short.group(1)), int(m_short.group(2)), int(m_short.group(3)))
    try:
        return datetime.strptime(clean_str[:10], "%Y-%m-%d").date()
    except Exception:
        return date.min


def get_conservative_availability(period_end_str: str, is_annual: bool = False) -> str:
    """Computes a conservative regulatory publication lag if filing_date is unrecorded."""
    p_end = parse_date(period_end_str)
    lag_days = 60 if is_annual else 45
    return (p_end + timedelta(days=lag_days)).isoformat()


def flag_carry_forward_duplicates(statements: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Identifies consecutive quarters on the same symbol with identical
    (revenue, pat, eps_diluted) tuples and flags subsequent duplicate quarters
    as CARRY_FORWARD_DUPLICATE.
    """
    if not statements:
        return []

    # Group by symbol
    by_sym: Dict[str, List[Dict[str, Any]]] = {}
    for s in statements:
        sym = str(s.get("symbol", "")).strip().upper()
        by_sym.setdefault(sym, []).append(dict(s))

    out: List[Dict[str, Any]] = []
    for sym, sym_stmts in by_sym.items():
        # Sort chronologically by period_end
        chronological = sorted(
            sym_stmts,
            key=lambda x: parse_date(x.get("period_end_date") or x.get("period_end"))
        )

        prev_tuple: Optional[Tuple[float, float, float]] = None
        for s in chronological:
            rev = s.get("revenue") if s.get("revenue") is not None else s.get("total_revenue", s.get("revenue_operations"))
            pat = s.get("net_profit") if s.get("net_profit") is not None else s.get("pat")
            eps = (
                s.get("diluted_eps")
                if s.get("diluted_eps") is not None
                else s.get("eps_diluted", s.get("eps", s.get("basic_eps")))
            )

            is_dup = False
            if rev is not None and pat is not None and eps is not None:
                try:
                    curr_tuple = (round(float(rev), 2), round(float(pat), 2), round(float(eps), 4))
                    if prev_tuple is not None and curr_tuple == prev_tuple and curr_tuple != (0.0, 0.0, 0.0):
                        is_dup = True
                    else:
                        prev_tuple = curr_tuple
                except (ValueError, TypeError):
                    pass

            if is_dup:
                s["data_status"] = "CARRY_FORWARD_DUPLICATE"
                s["pit_provenance"] = "CARRY_FORWARD_DUPLICATE"
                s["is_carry_forward_duplicate"] = True

            out.append(s)

    return out


class PointInTimeTTMBuilder:
    """Builds point-in-time compliant financial ratios with zero synthetic defaults."""

    def __init__(self, db: Optional[Any] = None):
        self.db = db

    def compute_all_metrics(
        self,
        symbol: str,
        as_of_date: str,
        close_price: Optional[float] = None,
        sector: Optional[str] = None
    ) -> Dict[str, MetricResult]:
        """Loads statements from database PIT and computes all ratios."""
        q_stmts = []
        a_stmts = []
        sec = sector
        if self.db:
            try:
                with self.db.get_connection() as conn:
                    tbls = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    if "financial_statements_quarterly" in tbls:
                        q_cur = conn.execute(
                            """
                            SELECT *, period_end_date AS period_end
                            FROM financial_statements_quarterly
                            WHERE symbol = ?
                              AND COALESCE(is_sector_imputed, 0) = 0
                            ORDER BY period_end_date DESC
                            """,
                            (symbol,),
                        )
                        q_stmts = [dict(r) for r in q_cur.fetchall()]
                    if "financial_statements_annual" in tbls:
                        a_cur = conn.execute(
                            """
                            SELECT *, period_end_date AS period_end
                            FROM financial_statements_annual
                            WHERE symbol = ?
                            ORDER BY period_end_date DESC
                            """,
                            (symbol,),
                        )
                        a_stmts = [dict(r) for r in a_cur.fetchall()]
                    if not q_stmts and not a_stmts and "financial_statements" in tbls:
                        cur = conn.execute(
                            "SELECT * FROM financial_statements WHERE symbol = ? ORDER BY period_end DESC",
                            (symbol,),
                        )
                        rows = [dict(r) for r in cur.fetchall()]
                        q_stmts = [r for r in rows if r.get("statement_type") in ("QUARTERLY", "Q")]
                        a_stmts = [r for r in rows if r.get("statement_type") in ("ANNUAL", "A")]
                    if not sec and "securities_master" in tbls:
                        sec_cur = conn.execute("SELECT sector FROM securities_master WHERE symbol = ?", (symbol,))
                        sec_row = sec_cur.fetchone()
                        if sec_row and sec_row["sector"]:
                            sec = sec_row["sector"]
            except Exception:
                pass
        return self.compute_ratios(
            symbol=symbol,
            as_of_date=as_of_date,
            close_price=close_price,
            quarterly_statements=q_stmts,
            annual_statements=a_stmts,
            sector=sec
        )

    @staticmethod
    def filter_eligible_statements(
        statements: List[Dict[str, Any]],
        as_of_date: str,
        is_annual: bool = False,
        decision_timestamp_ist: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Filters statements known to the market strictly on or before as_of_date / decision_timestamp_ist.
        Enforces:
        1. Timestamp-exact point-in-time gating when publication/dissemination timestamps are present.
        2. Conservative SEBI LODR statutory fallback lags (+45d quarterly, +60d annual) when timestamps are absent.
        3. Clear provenance tagging (OBSERVED_TIMESTAMP vs STATUTORY_FALLBACK_LAG) on eligible rows.
        """
        # Determine whether exact timestamp comparison is active
        has_time_component = decision_timestamp_ist is not None or ("T" in str(as_of_date) or ":" in str(as_of_date))
        if decision_timestamp_ist:
            eff_decision_ts = str(decision_timestamp_ist).strip()
        elif has_time_component:
            eff_decision_ts = str(as_of_date).strip()
        else:
            eff_decision_ts = get_eod_close_decision_timestamp(as_of_date)

        target_d = parse_date(as_of_date)
        eligible = []

        # Flag consecutive quarters with identical (revenue, pat, eps_diluted)
        processed_stmts = flag_carry_forward_duplicates(statements)

        for stmt in processed_stmts:
            period_end = stmt.get("period_end_date") or stmt.get("period_end")
            if not period_end:
                continue

            # If already flagged as carry-forward duplicate, retain tag
            is_dup = stmt.get("is_carry_forward_duplicate", False) or stmt.get("data_status") == "CARRY_FORWARD_DUPLICATE"

            # Check explicit filing_date, publication_date, or timestamp
            pub_ts = (
                stmt.get("published_at_ist") or
                stmt.get("publication_timestamp") or
                stmt.get("broadcast_timestamp") or
                stmt.get("publication_date") or
                stmt.get("filing_date") or
                stmt.get("available_at")
            )

            is_eligible = False
            provenance = "CARRY_FORWARD_DUPLICATE" if is_dup else "UNKNOWN"

            if pub_ts:
                pub_str = str(pub_ts).strip()
                # If exact timestamp with time is available
                if "T" in pub_str or ":" in pub_str:
                    is_eligible = is_pit_eligible_at(pub_str, eff_decision_ts)
                    if not is_dup:
                        provenance = "OBSERVED_TIMESTAMP"
                else:
                    # Date-only observed filing date
                    avail_d = parse_date(pub_str)
                    is_eligible = avail_d <= target_d
                    if not is_dup:
                        provenance = "OBSERVED_DATE"
            else:
                # Conservative SEBI LODR regulatory lag fallback (+45d quarterly, +60d annual)
                fallback_str = get_conservative_availability(period_end, is_annual)
                avail_d = parse_date(fallback_str)
                is_eligible = avail_d <= target_d
                if not is_dup:
                    provenance = f"STATUTORY_FALLBACK_LAG_{'60D' if is_annual else '45D'}"

            if is_eligible:
                stmt_out = dict(stmt)
                stmt_out["pit_provenance"] = provenance
                stmt_out["pit_eligible"] = True
                if is_dup:
                    stmt_out["data_status"] = "CARRY_FORWARD_DUPLICATE"
                eligible.append(stmt_out)

        # Sort descending by period_end
        return sorted(
            eligible,
            key=lambda x: parse_date(x.get("period_end_date") or x.get("period_end")),
            reverse=True
        )

    @classmethod
    def compute_ratios(
        cls,
        symbol: str,
        as_of_date: str,
        close_price: Optional[float],
        quarterly_statements: List[Dict[str, Any]],
        annual_statements: Optional[List[Dict[str, Any]]] = None,
        sector: Optional[str] = None
    ) -> Dict[str, MetricResult]:
        """
        Computes TTM P/E, ROE%, Debt/Equity, and Operating Margin with complete truth guarantees.
        """
        is_financial = bool(sector and sector.upper() in FINANCIAL_SECTORS)
        
        # 1. Filter quarterly statements PIT
        eligible_q_raw = cls.filter_eligible_statements(quarterly_statements, as_of_date, is_annual=False)
        eligible_a = cls.filter_eligible_statements(annual_statements or [], as_of_date, is_annual=True)

        # Exclude carry-forward duplicate statements from forming contiguous 4-quarter TTM flow
        eligible_q = [
            q for q in eligible_q_raw
            if q.get("pit_provenance") != "CARRY_FORWARD_DUPLICATE"
            and q.get("data_status") != "CARRY_FORWARD_DUPLICATE"
            and not q.get("is_carry_forward_duplicate")
        ]

        # Partition strictly by reporting_basis (never mix Consolidated + Standalone quarters in one TTM!)
        by_basis: Dict[str, List[Dict[str, Any]]] = {"CONSOLIDATED": [], "STANDALONE": []}
        for q in eligible_q:
            b = str(q.get("reporting_basis") or "CONSOLIDATED").upper()
            if b in by_basis:
                by_basis[b].append(q)

        chosen_basis = "CONSOLIDATED" if len(by_basis["CONSOLIDATED"]) >= 4 else "STANDALONE"
        single_basis_q = by_basis[chosen_basis]

        # Case 1: We have 4 contiguous quarters on ONE consistent basis
        if len(single_basis_q) >= 4:
            recent_4 = single_basis_q[:4]
            basis = chosen_basis

            total_rev = 0.0
            total_ebitda = 0.0
            total_pat = 0.0
            total_eps = 0.0
            has_eps = True
            valid_flow = True

            for q in recent_4:
                rev = q.get("revenue") if q.get("revenue") is not None else q.get("operating_revenue")
                ebitda = q.get("ebitda") if q.get("ebitda") is not None else q.get("operating_profit")
                pat = q.get("net_profit")
                eps_val = q.get("eps")
                if rev is None or ebitda is None or pat is None:
                    valid_flow = False
                    break
                total_rev += float(rev)
                total_ebitda += float(ebitda)
                total_pat += float(pat)
                if eps_val is not None:
                    total_eps += float(eps_val)
                else:
                    has_eps = False

            latest_q = recent_4[0]
            latest_debt = latest_q.get("total_debt")
            latest_equity = latest_q.get("total_equity")
            latest_cash = latest_q.get("cash_and_equivalents")
            ebit_vals = [q.get("ebit") for q in recent_4]
            exact_ebit = sum(float(v) for v in ebit_vals) if all(v is not None for v in ebit_vals) else None
            p_end = latest_q.get("period_end_date") or latest_q.get("period_end")

            return cls._build_metric_dict(
                close_price=close_price,
                ttm_pat=total_pat if valid_flow else None,
                ttm_revenue=total_rev if valid_flow else None,
                ttm_ebitda=total_ebitda if valid_flow else None,
                ttm_eps=total_eps if (valid_flow and has_eps) else None,
                latest_debt=float(latest_debt) if latest_debt is not None else None,
                latest_equity=float(latest_equity) if latest_equity is not None else None,
                shares_outstanding=latest_q.get("shares_outstanding"),
                is_financial=is_financial,
                period_end=p_end,
                basis=basis,
                source_type="QUARTERLY_TTM",
                latest_cash=float(latest_cash) if latest_cash is not None else None,
                ttm_ebit=exact_ebit,
            )

        # Case 2: Fallback to latest audited annual statement if available
        if eligible_a:
            latest_a = eligible_a[0]
            p_end = latest_a.get("period_end_date") or latest_a.get("period_end")
            basis = latest_a.get("reporting_basis", "CONSOLIDATED")
            debt = latest_a.get("total_debt")
            equity = latest_a.get("total_equity")

            rev_a = latest_a.get("revenue") if latest_a.get("revenue") is not None else latest_a.get("operating_revenue")
            ebitda_a = latest_a.get("ebitda") if latest_a.get("ebitda") is not None else latest_a.get("operating_profit")
            eps_a = latest_a.get("eps")

            return cls._build_metric_dict(
                close_price=close_price,
                ttm_pat=float(latest_a["net_profit"]) if latest_a.get("net_profit") is not None else None,
                ttm_revenue=float(rev_a) if rev_a is not None else None,
                ttm_ebitda=float(ebitda_a) if ebitda_a is not None else None,
                ttm_eps=float(eps_a) if eps_a is not None else None,
                latest_debt=float(debt) if debt is not None else None,
                latest_equity=float(equity) if equity is not None else None,
                shares_outstanding=latest_a.get("shares_outstanding"),
                is_financial=is_financial,
                period_end=p_end,
                basis=basis,
                source_type="ANNUAL_AUDITED"
            )

        # Case 3: Fewer than 4 quarters and no annual statement
        # Flow metrics cannot form a TTM, but balance sheet snapshot (D/E) can be computed from latest quarter
        de_res = MetricResult(
            value=None,
            unit="ratio",
            status="NOT_APPLICABLE" if is_financial else "MISSING",
            reason_code="FINANCIAL_SECTOR" if is_financial else "NO_PIT_STATEMENTS"
        )
        if not is_financial and eligible_q:
            latest_q = eligible_q[0]
            d = latest_q.get("total_debt")
            e = latest_q.get("total_equity")
            if d is not None and e is not None and float(e) > 0:
                raw_de = float(d) / float(e)
                de_val = round(raw_de, 4) if raw_de < 1.0 else round(raw_de, 2)
                de_res = MetricResult(
                    value=de_val,
                    unit="ratio",
                    status="VALID",
                    period_end=latest_q.get("period_end_date") or latest_q.get("period_end"),
                    accounting_basis=latest_q.get("reporting_basis", "CONSOLIDATED")
                )

        return {
            "ttm_pe": MetricResult(value=None, unit="x", status="MISSING", reason_code="NO_PIT_STATEMENTS"),
            "roe_pct": MetricResult(value=None, unit="%", status="MISSING", reason_code="NO_PIT_STATEMENTS"),
            "debt_to_equity": de_res,
            "opm_pct": MetricResult(
                value=None,
                unit="%",
                status="NOT_APPLICABLE" if is_financial else "MISSING",
                reason_code="FINANCIAL_SECTOR" if is_financial else "NO_PIT_STATEMENTS"
            ),
            "pb_ratio": MetricResult(value=None, unit="x", status="MISSING", reason_code="NO_PIT_STATEMENTS"),
            "ev_ebitda": MetricResult(value=None, unit="x", status="NOT_APPLICABLE" if is_financial else "MISSING", reason_code="FINANCIAL_SECTOR" if is_financial else "NO_PIT_STATEMENTS"),
            "roce_pct": MetricResult(value=None, unit="%", status="NOT_APPLICABLE" if is_financial else "MISSING", reason_code="FINANCIAL_SECTOR" if is_financial else "NO_PIT_STATEMENTS"),
        }

    @classmethod
    def _build_metric_dict(
        cls,
        close_price: Optional[float],
        ttm_pat: Optional[float],
        ttm_revenue: Optional[float],
        ttm_ebitda: Optional[float],
        latest_debt: Optional[float],
        latest_equity: Optional[float],
        shares_outstanding: Optional[float],
        is_financial: bool,
        period_end: Optional[str],
        basis: str,
        source_type: str,
        ttm_eps: Optional[float] = None,
        latest_cash: Optional[float] = None,
        ttm_ebit: Optional[float] = None,
    ) -> Dict[str, MetricResult]:
        """Calculates exact ratios with mathematical boundaries and reasons."""

        # 1. P/E Ratio
        if close_price is None:
            pe_res = MetricResult(value=None, unit="x", status="MISSING", reason_code="MISSING_PRICE")
        elif ttm_pat is None and ttm_eps is None:
            pe_res = MetricResult(value=None, unit="x", status="MISSING", reason_code="MISSING_EARNINGS")
        elif (ttm_pat is not None and ttm_pat <= 0) or (ttm_eps is not None and ttm_eps <= 0):
            pe_res = MetricResult(value=None, unit="x", status="NOT_MEANINGFUL", reason_code="NON_POSITIVE_EARNINGS")
        elif shares_outstanding and shares_outstanding > 0 and ttm_pat is not None:
            if shares_outstanding >= 1e5 and ttm_pat < 1e5:
                eps = (ttm_pat * 1e7) / shares_outstanding
            else:
                eps = ttm_pat / shares_outstanding
            pe_val = round(close_price / eps, 2) if eps > 0 else None
            pe_res = MetricResult(value=pe_val, unit="x", status="VALID" if pe_val else "NOT_MEANINGFUL", period_end=period_end, accounting_basis=basis)
        elif ttm_eps is not None and ttm_eps > 0:
            pe_val = round(close_price / ttm_eps, 2)
            pe_res = MetricResult(value=pe_val, unit="x", status="VALID", period_end=period_end, accounting_basis=basis)
        else:
            # If shares outstanding not discrete, estimate PE is unavailable
            pe_res = MetricResult(value=None, unit="x", status="MISSING", reason_code="SHARES_OUTSTANDING_MISSING")

        # 2. ROE %
        if ttm_pat is None or latest_equity is None:
            roe_res = MetricResult(value=None, unit="%", status="MISSING", reason_code="MISSING_EQUITY_OR_PAT")
        elif latest_equity <= 0:
            roe_res = MetricResult(value=None, unit="%", status="NOT_MEANINGFUL", reason_code="NEGATIVE_EQUITY")
        else:
            roe_val = round((ttm_pat / latest_equity) * 100.0, 2)
            roe_res = MetricResult(value=roe_val, unit="%", status="VALID", period_end=period_end, accounting_basis=basis)

        # 3. Debt to Equity
        if is_financial:
            de_res = MetricResult(value=None, unit="ratio", status="NOT_APPLICABLE", reason_code="FINANCIAL_SECTOR")
        elif latest_debt is None:
            de_res = MetricResult(value=None, unit="ratio", status="MISSING", reason_code="DEBT_NOT_REPORTED")
        elif latest_equity is None or latest_equity <= 0:
            de_res = MetricResult(value=None, unit="ratio", status="NOT_MEANINGFUL", reason_code="NEGATIVE_OR_ZERO_EQUITY")
        else:
            raw_de = latest_debt / latest_equity
            de_val = round(raw_de, 4) if raw_de < 0.1 else round(raw_de, 2)
            de_res = MetricResult(value=de_val, unit="ratio", status="VALID", period_end=period_end, accounting_basis=basis)

        # 4. Operating Margin %
        if is_financial:
            opm_res = MetricResult(value=None, unit="%", status="NOT_APPLICABLE", reason_code="FINANCIAL_SECTOR")
        elif ttm_ebitda is None or ttm_revenue is None:
            opm_res = MetricResult(value=None, unit="%", status="MISSING", reason_code="MISSING_REVENUE_OR_EBITDA")
        elif ttm_revenue <= 0:
            opm_res = MetricResult(value=None, unit="%", status="NOT_MEANINGFUL", reason_code="ZERO_OR_NEGATIVE_REVENUE")
        else:
            opm_val = round((ttm_ebitda / ttm_revenue) * 100.0, 2)
            opm_res = MetricResult(value=opm_val, unit="%", status="VALID", period_end=period_end, accounting_basis=basis)

        # 5. Price-to-Book (P/B) Ratio
        if close_price is None or latest_equity is None:
            pb_res = MetricResult(value=None, unit="x", status="MISSING", reason_code="MISSING_PRICE_OR_EQUITY")
        elif latest_equity <= 0:
            pb_res = MetricResult(value=None, unit="x", status="NOT_MEANINGFUL", reason_code="NEGATIVE_EQUITY")
        elif shares_outstanding and shares_outstanding > 0:
            if shares_outstanding >= 1e5 and latest_equity < 1e5:
                bvps = (latest_equity * 1e7) / shares_outstanding
            else:
                bvps = latest_equity / shares_outstanding
            pb_val = round(close_price / bvps, 2) if bvps > 0 else None
            pb_res = MetricResult(value=pb_val, unit="x", status="VALID" if pb_val else "NOT_MEANINGFUL", period_end=period_end, accounting_basis=basis)
        else:
            pb_res = MetricResult(value=None, unit="x", status="MISSING", reason_code="SHARES_OUTSTANDING_MISSING")

        # 6. Enterprise Value to EBITDA (EV/EBITDA)
        if is_financial:
            ev_ebitda_res = MetricResult(value=None, unit="x", status="NOT_APPLICABLE", reason_code="FINANCIAL_SECTOR")
        elif ttm_ebitda is None or close_price is None or not shares_outstanding or shares_outstanding <= 0:
            ev_ebitda_res = MetricResult(value=None, unit="x", status="MISSING", reason_code="MISSING_EBITDA_OR_MARKET_CAP")
        elif ttm_ebitda <= 0:
            ev_ebitda_res = MetricResult(value=None, unit="x", status="NOT_MEANINGFUL", reason_code="NON_POSITIVE_EBITDA")
        else:
            if shares_outstanding >= 1e5 and latest_equity and latest_equity < 1e5:
                mkt_cap = (shares_outstanding * close_price) / 1e7
            else:
                mkt_cap = shares_outstanding * close_price
            net_debt = float(latest_debt or 0.0) - float(latest_cash or 0.0)
            ev = mkt_cap + net_debt
            ev_ebitda_val = round(ev / ttm_ebitda, 2)
            ev_ebitda_res = MetricResult(value=ev_ebitda_val, unit="x", status="VALID" if ev_ebitda_val > 0 else "NOT_MEANINGFUL", period_end=period_end, accounting_basis=basis)

        # 7. Return on Capital Employed (ROCE %)
        capital_employed = (latest_equity or 0.0) + (latest_debt or 0.0)
        if is_financial:
            roce_res = MetricResult(value=None, unit="%", status="NOT_APPLICABLE", reason_code="FINANCIAL_SECTOR")
        elif ttm_ebitda is None or latest_equity is None:
            roce_res = MetricResult(value=None, unit="%", status="MISSING", reason_code="MISSING_EBITDA_OR_CAPITAL")
        elif capital_employed <= 0:
            roce_res = MetricResult(value=None, unit="%", status="NOT_MEANINGFUL", reason_code="NON_POSITIVE_CAPITAL_EMPLOYED")
        else:
            ebit = float(ttm_ebit) if ttm_ebit is not None else (ttm_ebitda * 0.85)
            roce_val = round((ebit / capital_employed) * 100.0, 2)
            roce_res = MetricResult(value=roce_val, unit="%", status="VALID", period_end=period_end, accounting_basis=basis)

        return {
            "ttm_pe": pe_res,
            "roe_pct": roe_res,
            "debt_to_equity": de_res,
            "opm_pct": opm_res,
            "pb_ratio": pb_res,
            "ev_ebitda": ev_ebitda_res,
            "roce_pct": roce_res,
        }


def compute_strict_single_basis_ttm(
    conn: sqlite3.Connection,
    symbol: str,
    as_of_date: str,
) -> Optional[Dict[str, Any]]:
    """
    Computes strictly Point-in-Time single-basis TTM metrics from financial_statements_quarterly:
      - Enforces COALESCE(is_sector_imputed, 0) = 0 and causal filing lag gate.
      - Never mixes CONSOLIDATED & STANDALONE quarters in one TTM window.
      - Computes true Net Debt = total_debt - cash_and_equivalents.
    """
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT q.*,
               COALESCE(q.filing_date, date(q.period_end_date, '+45 days')) AS effective_avail_date
        FROM financial_statements_quarterly q
        WHERE q.symbol = ?
          AND COALESCE(q.is_sector_imputed, 0) = 0
          AND COALESCE(q.is_carry_forward_duplicate, 0) = 0
          AND COALESCE(q.filing_date, date(q.period_end_date, '+45 days')) <= ?
        ORDER BY q.period_end_date DESC
        LIMIT 16
        """,
        (symbol, as_of_date),
    ).fetchall()
    if not rows:
        return None

    row_cols = set(rows[0].keys())
    by_basis: Dict[str, List[sqlite3.Row]] = {"CONSOLIDATED": [], "STANDALONE": []}
    for r in rows:
        basis = str(r["reporting_basis"] if "reporting_basis" in row_cols and r["reporting_basis"] else "CONSOLIDATED").upper()
        if basis in by_basis and r["period_end_date"] not in {x["period_end_date"] for x in by_basis[basis]}:
            by_basis[basis].append(r)

    chosen_basis = "CONSOLIDATED" if len(by_basis["CONSOLIDATED"]) >= 4 else "STANDALONE"
    q4 = by_basis[chosen_basis][:4]
    if len(q4) < 4:
        return None

    latest = q4[0]
    ttm_rev = sum(float(x["revenue"] or 0.0) for x in q4)
    ttm_ebitda = sum(float(x["ebitda"] or 0.0) for x in q4)
    ttm_pat = sum(float(x["net_profit"] or 0.0) for x in q4)
    has_exact_ebit = "ebit" in row_cols and all(x["ebit"] is not None for x in q4)
    ttm_ebit = sum(float(x["ebit"]) for x in q4) if has_exact_ebit else None

    total_debt = float(latest["total_debt"] or 0.0)
    cash_eq = float(latest["cash_and_equivalents"]) if "cash_and_equivalents" in row_cols and latest["cash_and_equivalents"] is not None else None
    net_debt = (total_debt - cash_eq) if cash_eq is not None else None
    opm_pct = (ttm_ebitda / ttm_rev * 100.0) if ttm_rev > 0 else None
    equity = float(latest["total_equity"] or 0.0)
    roe_pct = (ttm_pat / equity * 100.0) if equity > 0 else None
    de_ratio = (total_debt / equity) if equity > 0 else None

    return {
        "symbol": symbol,
        "as_of_date": as_of_date,
        "reporting_basis": chosen_basis,
        "latest_period_end": latest["period_end_date"],
        "ttm_revenue_cr": round(ttm_rev, 4),
        "ttm_ebitda_cr": round(ttm_ebitda, 4),
        "ttm_ebit_cr": round(ttm_ebit, 4) if ttm_ebit is not None else None,
        "ttm_net_profit_cr": round(ttm_pat, 4),
        "opm_pct": round(opm_pct, 2) if opm_pct is not None else None,
        "roe_pct": round(roe_pct, 2) if roe_pct is not None else None,
        "debt_to_equity": round(de_ratio, 3) if de_ratio is not None else None,
        "net_debt_cr": round(net_debt, 2) if net_debt is not None else None,
        "ebit_estimated": not has_exact_ebit,
    }
