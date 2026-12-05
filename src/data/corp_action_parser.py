"""
src/data/corp_action_parser.py
Deterministic NSE Corporate Action Parser & Price-Basis-Safe Total Return Adjustment.
Prevents face-value split misparses (e.g., From Rs 5/- To Re 1/- => 0.2, never 0.1)
and guarantees split adjustments are never applied twice onto VENDOR_ADJUSTED bars.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd

RE_FACE_VALUE_SPLIT = re.compile(
    r"FACE\s+VALUE\s+SPLIT.*?FROM\s+(?:RS\.?|RE\.?|INR)\s*(\d+(?:\.\d+)?)\s*/-?\s*TO\s+(?:RS\.?|RE\.?|INR)\s*(\d+(?:\.\d+)?)\s*/-?",
    re.IGNORECASE,
)
RE_BONUS_RATIO = re.compile(r"BONUS\s+(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
RE_DIVIDEND_INR = re.compile(r"(?:DIVIDEND|DIV).*?(?:RS\.?|RE\.?|INR)\s*(\d+(?:\.\d+)?)", re.IGNORECASE)


@dataclass(frozen=True)
class ParsedCorporateAction:
    action_category: str         # 'CAPITAL_ACTION' | 'DIVIDEND'
    action_type: str             # 'SPLIT' | 'BONUS' | 'DIVIDEND'
    price_multiplier: float      # Applied to historical pre-ex_date prices (< ex_date)
    share_multiplier: float      # Applied to share quantities held across ex_date
    cash_dividend_inr: float     # Per-share cash dividend if action_type == 'DIVIDEND'


def parse_nse_purpose_string(purpose: str, pre_ex_close: Optional[float] = None) -> Optional[ParsedCorporateAction]:
    """
    Strictly validates NSE Corporate Action purpose strings.
    - Face Value Split: 'From Rs 5/- To Re 1/-' -> price_multiplier = 0.20, share_multiplier = 5.0
    - Bonus: 'Bonus 1:1' -> share_multiplier = 2.0, price_multiplier = 0.50
    """
    txt = " ".join((purpose or "").split())
    m_split = RE_FACE_VALUE_SPLIT.search(txt)
    if m_split:
        old_fv = float(m_split.group(1))
        new_fv = float(m_split.group(2))
        if old_fv > new_fv > 0.0:
            price_mult = round(new_fv / old_fv, 8)
            share_mult = round(old_fv / new_fv, 8)
            return ParsedCorporateAction("CAPITAL_ACTION", "SPLIT", price_mult, share_mult, 0.0)

    m_bonus = RE_BONUS_RATIO.search(txt)
    if m_bonus:
        new_shares = float(m_bonus.group(1))
        base_shares = float(m_bonus.group(2))
        if new_shares > 0 and base_shares > 0:
            share_mult = (base_shares + new_shares) / base_shares
            price_mult = base_shares / (base_shares + new_shares)
            return ParsedCorporateAction("CAPITAL_ACTION", "BONUS", round(price_mult, 8), round(share_mult, 8), 0.0)

    m_div = RE_DIVIDEND_INR.search(txt)
    if m_div:
        div_inr = float(m_div.group(1))
        if div_inr > 0.0 and pre_ex_close and pre_ex_close > div_inr:
            price_mult = (pre_ex_close - div_inr) / pre_ex_close
            return ParsedCorporateAction("DIVIDEND", "DIVIDEND", round(price_mult, 8), 1.0, div_inr)

    return None


def compute_basis_safe_total_return(bars_df: pd.DataFrame, actions_df: pd.DataFrame) -> pd.DataFrame:
    """
    Recomputes exact backward total-return adjusted close (adj_close) & cumulative adj_factor_cum:
      - Applies CAPITAL_ACTION (SPLIT/BONUS) multipliers ONLY to rows with price_basis == 'RAW_EXCHANGE'.
      - Applies DIVIDEND reinvestment factor monotonically backwards cleanly.
    """
    df = bars_df.sort_values("trading_date").copy()
    df["adj_factor_cum"] = 1.0
    if df.empty:
        return df

    dates = df["trading_date"].astype(str).to_numpy()
    raw_closes = df["close"].to_numpy(dtype=np.float64)
    bases = df.get("price_basis", pd.Series("RAW_EXCHANGE", index=df.index)).astype(str).to_numpy()
    factors = np.ones(len(df), dtype=np.float64)

    if not actions_df.empty:
        for _, act in actions_df.sort_values("ex_date").iterrows():
            ex_d = str(act["ex_date"])
            cat = str(act.get("action_category") or ("DIVIDEND" if str(act.get("action_type", "")).upper() == "DIVIDEND" else "CAPITAL_ACTION"))
            mult = float(act["adjustment_factor"])
            if not (0.01 <= mult < 1.0 or 1.0 < mult <= 20.0):
                continue
            pre_mask = dates < ex_d
            if cat == "CAPITAL_ACTION":
                apply_mask = pre_mask & (bases == "RAW_EXCHANGE")
            else:
                apply_mask = pre_mask
            factors[apply_mask] *= mult

    df["adj_factor_cum"] = factors
    df["adj_close"] = np.round(raw_closes * factors, 4)
    return df
