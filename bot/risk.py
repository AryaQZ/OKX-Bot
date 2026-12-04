"""Manajemen posisi: sizing, stop loss, TP parsial, trailing stop, time stop.
Logika ini dipakai sama persis oleh backtest dan bot live."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class Position:
    symbol: str
    entry_time: str
    entry_price: float
    qty: float
    initial_qty: float
    stop: float
    r: float                      # risiko per unit (entry - stop awal)
    cost: float                   # USDT yang dikeluarkan (termasuk fee)
    entry_score: int = 0
    regime: str = ""
    trigger: str = ""
    tp1_done: bool = False
    tight: bool = False
    highest_close: float = 0.0
    bars_held: int = 0
    proceeds: float = 0.0         # USDT yang sudah diterima dari penjualan parsial
    notes: list = field(default_factory=list)

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        return cls(**d)


def plan_entry(price: float, atr: float, equity: float, cash: float, cfg):
    """Return (nilai_usdt, stop, r) atau None jika tidak layak."""
    rk = cfg.risk
    if atr is None or atr != atr or atr <= 0:
        return None
    stop = price - rk.stop_atr_mult * atr
    stop = max(stop, price * (1 - rk.max_stop_pct / 100))
    r = price - stop
    if r <= 0:
        return None
    risk_usdt = equity * rk.risk_per_trade_pct / 100
    value = risk_usdt / r * price
    # OKX mengunci tambahan ~5% dana saat market buy (risk check) -> maks 94% cash
    value = min(value, equity * rk.max_position_pct / 100, cash * 0.94)
    # batas nominal tetap per trade (USDT), 0 / kosong = tidak dibatasi
    cap_usdt = float(rk.get("max_position_usdt") or 0)
    if cap_usdt > 0:
        value = min(value, cap_usdt)
    if value < rk.min_order_usdt:
        return None
    return value, stop, r


def on_candle_close(pos: Position, row, cfg) -> tuple[str, str] | None:
    """Dipanggil setiap candle 1H tutup. Update trailing; return ('sell_all', alasan) jika exit."""
    rk, s = cfg.risk, cfg.strategy
    close, atr = float(row["close"]), float(row["atr"])
    pos.bars_held += 1
    pos.highest_close = max(pos.highest_close, close)

    peak = int(row["peak_score"])
    if peak >= s.peak_exit_score:
        return "sell_all", f"peak({peak}:{row['peak_flags']})"
    if peak >= s.peak_tighten_score and not pos.tight:
        pos.tight = True
        pos.notes.append(f"tight@{row.name}:{row['peak_flags']}")

    activated = pos.tp1_done or pos.highest_close >= pos.entry_price + pos.r
    if activated or pos.tight:
        mult = rk.trail_atr_mult_tight if pos.tight else rk.trail_atr_mult
        pos.stop = max(pos.stop, pos.highest_close - mult * atr)

    if pos.bars_held >= rk.max_hold_bars and pos.highest_close < pos.entry_price + 0.5 * pos.r:
        return "sell_all", "time_stop"
    return None


def check_intrabar(pos: Position, high: float, low: float, cfg):
    """Cek SL / TP1 terhadap range harga. Return list aksi:
    [('sell_all', harga, alasan)] atau [('sell_part', harga, fraksi, 'tp1')].
    Konservatif: jika SL dan TP tersentuh di bar yang sama, SL dianggap duluan."""
    rk = cfg.risk
    if low <= pos.stop:
        reason = "trail_stop" if pos.stop >= pos.entry_price else "stop_loss"
        return [("sell_all", pos.stop, reason)]
    tp1 = pos.entry_price + rk.tp1_r * pos.r
    if not pos.tp1_done and high >= tp1:
        return [("sell_part", tp1, rk.tp1_fraction, "tp1")]
    return []


def after_tp1(pos: Position, cfg) -> None:
    fee = (cfg.fees.taker_pct + cfg.fees.slippage_pct) / 100
    pos.tp1_done = True
    pos.stop = max(pos.stop, pos.entry_price * (1 + 2 * fee))   # breakeven + fee


def pnl_at(pos: Position, price: float, cfg) -> float:
    """PnL bersih (USDT) jika SELURUH sisa posisi dijual di `price` (termasuk fee & slippage jual)."""
    f = cfg.fees
    return pos.qty * price * (1 - f.slippage_pct / 100) * (1 - f.taker_pct / 100) + pos.proceeds - pos.cost
