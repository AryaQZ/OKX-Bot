"""Manajemen posisi Futures (Isolated Margin Long & Short).
Logika ini dipakai SAMA PERSIS oleh futures_backtest.py dan futures_live.py.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

from .futures_daily import is_daily


@dataclass
class FuturesPosition:
    symbol: str
    side: str                     # "long" atau "short"
    entry_time: str
    entry_price: float
    contracts: float              # jumlah kontrak OKX tersisa
    initial_contracts: float
    ct_val: float                 # ukuran koin per 1 kontrak OKX (qty koin = contracts * ct_val)
    leverage: float
    margin: float                 # margin tersisa di posisi (USDT)
    initial_margin: float         # margin awal saat buka posisi (USDT)
    notional: float               # nilai notional awal (USDT)
    stop: float
    r: float                      # jarak SL awal per 1 koin (abs(entry - stop_awal))
    tp1: float
    tp2: float | None = None
    tp1_done: bool = False
    extreme_close: float = 0.0    # highest_close (long) atau lowest_close (short)
    bars_held: int = 0
    realized_pnl: float = 0.0     # PnL bersih yang sudah terealisasi (parsial + fee/funding)
    fees_paid: float = 0.0
    sl_algo_id: str = ""          # ID order OCO (SL + TP2) di server OKX
    tp1_algo_id: str = ""         # ID order TP1 parsial (50%) di server OKX
    entry_score: int = 0
    regime: str = ""
    trigger: str = ""
    notes: list = field(default_factory=list)

    @property
    def qty(self) -> float:
        """Jumlah unit koin base tersisa (= contracts * ct_val)."""
        return self.contracts * self.ct_val

    @property
    def initial_qty(self) -> float:
        return self.initial_contracts * self.ct_val

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        return cls(**d)


LONG_REGIMES = ("ALTSEASON", "RISK_ON", "BTC_LED", "ALT_ROTATE")
SHORT_REGIMES = ("BTC_DOMINANT", "RISK_OFF", "ALT_BLEED")


def regime_size_mult(regime, side: str, fcfg) -> float:
    """Pengali porsi per kondisi dominance (futures.risk.regime_size_mult). Hanya berlaku jika arah entry
    sama dengan arah kondisinya (long di kondisi long, short di kondisi short); selain itu 1.0.
    NEUTRAL tidak pernah dikali (sudah punya ukuran sendiri: neutral_risk_pct)."""
    m = fcfg.risk.get("regime_size_mult") or {}
    reg = str(regime or "")
    if not m or (side == "long" and reg not in LONG_REGIMES) or (side == "short" and reg not in SHORT_REGIMES):
        return 1.0
    return float(m.get(reg, 1.0))


def entry_fcfg_for(row, fcfg, side: str | None = None):
    """Config sizing untuk 1 sinyal:
    - sinyal mode NEUTRAL memakai risiko & margin maks yang lebih kecil;
    - porsi per kondisi dominance: risiko per trade & batas margin dikali regime_size_mult
      (riset D4: BTC_LED & RISK_OFF 1.15x, RISK_ON 0.75x, kondisi langka 0.5x)."""
    import copy
    out = fcfg
    if bool(row.get("is_neutral_sig", False)):
        st = fcfg.strategy
        out = copy.deepcopy(fcfg)
        out["risk"]["risk_per_trade_pct"] = float(st.get("neutral_risk_pct", 1.5))
        out["risk"]["max_margin_usdt"] = float(st.get("neutral_max_margin_usdt", 35.0))
    if side is None:
        side = "long" if bool(row.get("long_sig", False)) else "short"
    k = regime_size_mult(row.get("regime", ""), side, fcfg)
    if k != 1.0:
        out = copy.deepcopy(out)
        for key in ("risk_per_trade_pct", "max_margin_usdt", "max_margin_pct"):
            if out["risk"].get(key):
                out["risk"][key] = float(out["risk"][key]) * k
    return out


def plan_futures_entry(side: str, price: float, atr: float, equity: float,
                       free_cash: float, fcfg):
    """Return dict sizing {notional, margin, stop, r, tp1, tp2} atau None jika tidak layak."""
    rk = fcfg.risk
    if atr is None or atr != atr or atr <= 0 or price <= 0:
        return None
    lev = float(rk.get("leverage", 2.0))
    r = min(float(rk.stop_atr_mult) * atr, price * float(rk.max_stop_pct) / 100.0)
    # SL minimal (% harga): koin sangat tenang (mis. TRX) dapat SL < 1% -> biaya & goyangan kecil
    # memakan jaraknya. TP1/TP2 ikut melebar karena kelipatan jarak SL. 0 = nonaktif.
    r = max(r, price * float(rk.get("min_stop_pct") or 0) / 100.0)
    if r <= 0:
        return None

    if side == "long":
        stop = price - r
        tp1 = price + float(rk.tp1_r) * r
        tp2 = price + float(rk.tp2_r) * r if rk.get("tp2_r") else None
    else:
        stop = price + r
        tp1 = price - float(rk.tp1_r) * r
        tp2 = price - float(rk.tp2_r) * r if rk.get("tp2_r") else None

    # porsi dihitung dari equity_use_pct% modal (sisanya cadangan); default 100%
    equity = equity * float(rk.get("equity_use_pct") or 100.0) / 100.0
    risk_usdt = equity * float(rk.risk_per_trade_pct) / 100.0
    notional_risk = risk_usdt / r * price
    caps = [notional_risk, free_cash * 0.92 * lev]
    max_m_pct = float(rk.get("max_margin_pct") or 0)
    if max_m_pct > 0:
        caps.append(equity * max_m_pct / 100.0 * lev)
    max_m_usdt = float(rk.get("max_margin_usdt") or 0)
    if max_m_usdt > 0:
        caps.append(max_m_usdt * lev)

    notional = min(caps)
    margin = notional / lev
    if margin < float(rk.get("min_margin_usdt", 5.0)):
        return None
    return {
        "notional": notional,
        "margin": margin,
        "leverage": lev,
        "stop": stop,
        "r": r,
        "tp1": tp1,
        "tp2": tp2,
    }


def check_futures_intrabar(pos: FuturesPosition, high: float, low: float, fcfg):
    """Cek SL / TP1 / TP2 terhadap range harga (konservatif: SL dicek paling dulu).
    Return list aksi: ('close_all', price, reason) atau ('close_part', price, frac, 'tp1').
    """
    rk = fcfg.risk
    if pos.side == "long":
        if low <= pos.stop:
            reason = "trail_stop" if pos.stop >= pos.entry_price else "stop_loss"
            return [("close_all", pos.stop, reason)]
        acts = []
        if not pos.tp1_done and float(rk.tp1_fraction) > 0 and high >= pos.tp1:
            acts.append(("close_part", pos.tp1, float(rk.tp1_fraction), "tp1"))
        if pos.tp2 is not None and high >= pos.tp2:
            acts.append(("close_all", pos.tp2, "tp2"))
        return acts
    else:
        if high >= pos.stop:
            reason = "trail_stop" if pos.stop <= pos.entry_price else "stop_loss"
            return [("close_all", pos.stop, reason)]
        acts = []
        if not pos.tp1_done and float(rk.tp1_fraction) > 0 and low <= pos.tp1:
            acts.append(("close_part", pos.tp1, float(rk.tp1_fraction), "tp1"))
        if pos.tp2 is not None and low <= pos.tp2:
            acts.append(("close_all", pos.tp2, "tp2"))
        return acts


def after_futures_tp1(pos: FuturesPosition, fcfg) -> None:
    """Pindahkan SL ke breakeven + buffer fee/slippage setelah TP1 terisi."""
    f = fcfg.fees
    buf = 2.0 * (float(f.taker_pct) + float(f.slippage_pct)) / 100.0
    pos.tp1_done = True
    if pos.side == "long":
        pos.stop = max(pos.stop, pos.entry_price * (1.0 + buf))
    else:
        pos.stop = min(pos.stop, pos.entry_price * (1.0 - buf))


def on_futures_candle_close(pos: FuturesPosition, row, fcfg) -> tuple[str, str] | None:
    """Update pelindung SL parsial, trailing stop & time stop setiap candle 1H tutup."""
    rk = fcfg.risk
    close, atr = float(row["close"]), float(row["atr"])
    pos.bars_held += 1
    if is_daily(pos):
        # long harian: SL hanya digeser sekali sehari oleh futures_daily.on_daily_close (ATR harian),
        # tanpa pelindung SL, trailing 1H maupun time stop.
        return None
    trail_mult = float(rk.trail_atr_mult)
    prot_at = float(rk.get("sl_protect_at_r") or 0.0)
    prot_to = float(rk.get("sl_protect_to_r", -0.3))

    if pos.side == "long":
        pos.extreme_close = max(pos.extreme_close or pos.entry_price, close)
        if not pos.tp1_done and prot_at > 0 and pos.r > 0 and close >= pos.entry_price + prot_at * pos.r:
            pos.stop = max(pos.stop, pos.entry_price + prot_to * pos.r)
        if pos.tp1_done or pos.extreme_close >= pos.entry_price + pos.r:
            pos.stop = max(pos.stop, pos.extreme_close - trail_mult * atr)
        if pos.bars_held >= int(rk.max_hold_bars) and pos.extreme_close < pos.entry_price + 0.5 * pos.r:
            return "close_all", "time_stop"
    else:
        pos.extreme_close = min(pos.extreme_close or pos.entry_price, close)
        if not pos.tp1_done and prot_at > 0 and pos.r > 0 and close <= pos.entry_price - prot_at * pos.r:
            pos.stop = min(pos.stop, pos.entry_price - prot_to * pos.r)
        if pos.tp1_done or pos.extreme_close <= pos.entry_price - pos.r:
            pos.stop = min(pos.stop, pos.extreme_close + trail_mult * atr)
        if pos.bars_held >= int(rk.max_hold_bars) and pos.extreme_close > pos.entry_price - 0.5 * pos.r:
            return "close_all", "time_stop"
    return None


def futures_unrealized_pnl(pos: FuturesPosition, price: float) -> float:
    """Unrealized PnL (USDT) dari sisa kontrak di `price` (belum termasuk fee keluar)."""
    if pos.side == "long":
        return (price - pos.entry_price) * pos.qty
    return (pos.entry_price - price) * pos.qty


def futures_pnl_at(pos: FuturesPosition, price: float, fcfg) -> float:
    """Estimasi total PnL bersih (USDT) jika seluruh sisa posisi ditutup di `price`."""
    f = fcfg.fees
    slip = float(f.slippage_pct) / 100.0
    fee = float(f.taker_pct) / 100.0
    fill = price * (1.0 - slip) if pos.side == "long" else price * (1.0 + slip)
    gross = (fill - pos.entry_price) * pos.qty if pos.side == "long" else (pos.entry_price - fill) * pos.qty
    exit_fee = pos.qty * fill * fee
    return pos.realized_pnl + gross - exit_fee
