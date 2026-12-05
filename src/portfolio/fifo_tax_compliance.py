"""
src/portfolio/fifo_tax_compliance.py
Indian Income Tax Act FIFO Tax-Lot Engine, Corporate-Action Lot Adjustment,
Once-Per-(Account, SellDate, ISIN) CDSL DP Charge Allocator,
Finance Act 2024 STCG (20%) / LTCG (12.5%, Rs 1.25L FY exemption), & Money-Weighted XIRR.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from src.portfolio.fee_engine import ANGEL_ONE_DP_CHARGE

STCG_RATE = 0.20            # Finance Act 2024 (Sec 111A post 23-Jul-2024)
LTCG_RATE = 0.125           # Finance Act 2024 (Sec 112A)
LTCG_FY_EXEMPTION_INR = 125_000.0
LTCG_HOLDING_DAYS_THRESHOLD = 365


def indian_fy_label(dt_str: str) -> str:
    d = date.fromisoformat(dt_str[:10])
    start_year = d.year if d.month >= 4 else d.year - 1
    return f"FY{start_year}-{(start_year + 1) % 100:02d}"


def compute_xirr(cashflows: List[Tuple[str, float]], guess: float = 0.12) -> Optional[float]:
    """
    Bracketed bisection solver for exact money-weighted CAGR (%).
    Cashflows: (-deposit, +withdrawal, +final_portfolio_nav).
    """
    if len(cashflows) < 2:
        return None
    parsed = sorted((date.fromisoformat(d[:10]), float(cf)) for d, cf in cashflows)
    if not (any(cf < 0 for _, cf in parsed) and any(cf > 0 for _, cf in parsed)):
        return None
    d0 = parsed[0][0]
    days = [(dt - d0).days / 365.0 for dt, _ in parsed]
    vals = [cf for _, cf in parsed]

    def npv(rate: float) -> float:
        base = 1.0 + rate
        if base <= 1e-6:
            return float("inf")
        return sum(v / (base ** t) for t, v in zip(days, vals))

    lo, hi = -0.95, 5.0
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(100):
        mid = 0.5 * (lo + hi)
        f_mid = npv(mid)
        if abs(f_mid) < 1e-7:
            return round(mid * 100.0, 2)
        if f_lo * f_mid <= 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    return round(0.5 * (lo + hi) * 100.0, 2)


@dataclass
class TaxLot:
    lot_id: str
    symbol: str
    isin: str
    acquired_date: str
    remaining_qty: float
    cost_per_share_inr: float


@dataclass
class ClosedLotMatch:
    buy_lot_id: str
    sell_exec_id: str
    symbol: str
    isin: str
    buy_date: str
    sell_date: str
    financial_year: str
    matched_qty: float
    buy_price_inr: float
    sell_price_inr: float
    holding_days: int
    tax_bucket: str              # 'STCG' | 'LTCG'
    gross_gain_inr: float
    allocated_charges_inr: float
    dp_charge_inr: float
    net_gain_inr: float


def apply_corporate_action_to_lots(
    lots: List[TaxLot],
    action_type: str,
    ex_date: str,
    ratio_multiplier: float,
) -> None:
    """
    Splits preserve original acquired_date & scale qty / divide COA.
    Bonus shares create zero-cost lots dated ex_date per IT Act Sec 55(2)(aa).
    """
    new_bonus_lots: List[TaxLot] = []
    act = action_type.upper()
    for lot in lots:
        if lot.acquired_date >= ex_date or lot.remaining_qty <= 0 or ratio_multiplier <= 0:
            continue
        if act == "SPLIT":
            lot.remaining_qty *= ratio_multiplier
            lot.cost_per_share_inr /= ratio_multiplier
        elif act == "BONUS":
            bonus_qty = lot.remaining_qty * ratio_multiplier
            new_bonus_lots.append(
                TaxLot(
                    lot_id=f"{lot.lot_id}:BONUS:{ex_date}",
                    symbol=lot.symbol,
                    isin=lot.isin,
                    acquired_date=ex_date,
                    remaining_qty=bonus_qty,
                    cost_per_share_inr=0.0,
                )
            )
    lots.extend(new_bonus_lots)
    lots.sort(key=lambda x: (x.acquired_date, x.lot_id))


def allocate_cdsl_dp_charges(
    sell_events: List[Dict[str, Any]],
    dp_fee_per_isin_day: float = ANGEL_ONE_DP_CHARGE,
) -> Dict[Tuple[str, str, str], float]:
    """
    Debits CDSL DP charge (Rs 23.60) STRICTLY ONCE per unique (account_id, sell_date, isin),
    never once per closed FIFO lot when a single sell closes multiple prior buy lots.
    """
    debits: Dict[Tuple[str, str, str], float] = {}
    for ev in sell_events:
        acct = str(ev.get("account_id") or "default").strip()
        s_date = str(ev.get("sell_date") or ev.get("trade_date") or "")[:10]
        isin = str(ev.get("isin") or ev.get("symbol") or "").strip().upper()
        qty = float(ev.get("qty") or ev.get("matched_qty") or 0.0)
        if s_date and isin and qty > 0:
            key = (acct, s_date, isin)
            if key not in debits:
                debits[key] = round(float(dp_fee_per_isin_day), 2)
    return debits


def match_fifo_lots_with_tax(
    lots: List[TaxLot],
    sell_exec_id: str,
    sell_date: str,
    sell_qty: float,
    sell_price_inr: float,
    total_leg_charges_inr: float = 0.0,
    is_first_sell_of_isin_today: bool = True,
    dp_fee_per_isin_day: float = ANGEL_ONE_DP_CHARGE,
) -> Tuple[List[ClosedLotMatch], float]:
    """
    Matches a SELL execution against open FIFO TaxLots:
      - Debits CDSL DP charge (Rs 23.60) ONCE for the (sell_date, isin) settlement event
        (pro-rated across matched lots only summing to Rs 23.60 total, NEVER N * 23.60).
      - Classifies each lot match as STCG (<=365d) or LTCG (>365d).
    Returns (closed_matches, unmatched_sell_qty).
    """
    lots.sort(key=lambda x: (x.acquired_date, x.lot_id))
    remaining_to_sell = float(sell_qty)
    matches: List[ClosedLotMatch] = []
    s_dt = date.fromisoformat(sell_date[:10])
    fy_lbl = indian_fy_label(sell_date)

    # First pass to determine matched quantities per lot for proportional charge & single DP split
    staged: List[Tuple[TaxLot, float]] = []
    for lot in lots:
        if remaining_to_sell <= 1e-9:
            break
        if lot.remaining_qty <= 1e-9:
            continue
        take = min(lot.remaining_qty, remaining_to_sell)
        lot.remaining_qty -= take
        remaining_to_sell -= take
        staged.append((lot, take))

    total_matched = sum(q for _, q in staged)
    total_dp = round(dp_fee_per_isin_day, 2) if (is_first_sell_of_isin_today and total_matched > 0) else 0.0

    for idx, (lot, take) in enumerate(staged):
        share = take / total_matched if total_matched > 0 else 0.0
        leg_chg = round(total_leg_charges_inr * share, 2)
        dp_chg = round(total_dp * share, 2) if idx < len(staged) - 1 else round(
            total_dp - sum(m.dp_charge_inr for m in matches), 2
        )
        b_dt = date.fromisoformat(lot.acquired_date[:10])
        h_days = max(0, (s_dt - b_dt).days)
        bucket = "LTCG" if h_days > LTCG_HOLDING_DAYS_THRESHOLD else "STCG"
        gross = round((sell_price_inr - lot.cost_per_share_inr) * take, 2)
        net = round(gross - leg_chg - dp_chg, 2)
        matches.append(
            ClosedLotMatch(
                buy_lot_id=lot.lot_id,
                sell_exec_id=sell_exec_id,
                symbol=lot.symbol,
                isin=lot.isin,
                buy_date=lot.acquired_date,
                sell_date=sell_date[:10],
                financial_year=fy_lbl,
                matched_qty=round(take, 6),
                buy_price_inr=round(lot.cost_per_share_inr, 4),
                sell_price_inr=round(sell_price_inr, 4),
                holding_days=h_days,
                tax_bucket=bucket,
                gross_gain_inr=gross,
                allocated_charges_inr=leg_chg,
                dp_charge_inr=dp_chg,
                net_gain_inr=net,
            )
        )
    return matches, round(max(0.0, remaining_to_sell), 6)


def compute_fy_tax_summary(matches: List[ClosedLotMatch]) -> Dict[str, Dict[str, float]]:
    """Aggregates STCG (20%) & LTCG (12.5% above Rs 1.25L exemption) per Indian FY."""
    by_fy: Dict[str, Dict[str, float]] = {}
    for m in matches:
        b = by_fy.setdefault(
            m.financial_year,
            {
                "stcg_net_gain": 0.0,
                "ltcg_net_gain": 0.0,
                "ltcg_exemption_used": 0.0,
                "stcg_tax_inr": 0.0,
                "ltcg_tax_inr": 0.0,
                "total_tax_inr": 0.0,
                "total_dp_charges_inr": 0.0,
            },
        )
        b["total_dp_charges_inr"] = round(b["total_dp_charges_inr"] + m.dp_charge_inr, 2)
        if m.tax_bucket == "LTCG":
            b["ltcg_net_gain"] = round(b["ltcg_net_gain"] + m.net_gain_inr, 2)
        else:
            b["stcg_net_gain"] = round(b["stcg_net_gain"] + m.net_gain_inr, 2)

    for fy, b in by_fy.items():
        stcg_taxable = max(0.0, b["stcg_net_gain"])
        b["stcg_tax_inr"] = round(stcg_taxable * STCG_RATE, 2)
        ltcg_pos = max(0.0, b["ltcg_net_gain"])
        ex_used = min(ltcg_pos, LTCG_FY_EXEMPTION_INR)
        b["ltcg_exemption_used"] = round(ex_used, 2)
        b["ltcg_tax_inr"] = round(max(0.0, ltcg_pos - ex_used) * LTCG_RATE, 2)
        b["total_tax_inr"] = round(b["stcg_tax_inr"] + b["ltcg_tax_inr"], 2)
    return by_fy
