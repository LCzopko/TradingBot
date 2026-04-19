"""
BTC AutoTrader — Paper Trading
Strategia:
  BUY  — gdy cena spadnie o 5% od ostatniego zakupu (lub ceny startowej)
  SELL — gdy cena wzrośnie o 15% od avg ceny zakupu (frakcja pozycji)

Position sizing dynamiczny (EMA-20):
  BUY  | EMA wyżej o  <5%  → 30% gotówki
        | EMA wyżej o 5-10% → 40% gotówki
        | EMA wyżej o >10%  → 50% gotówki
  SELL | cena wyżej EMA o  <5%  → 30% pozycji
        | cena wyżej EMA o 5-10% → 40% pozycji
        | cena wyżej EMA o >10%  → 50% pozycji

Poprawki bugów vs poprzednia wersja:
  - Po częściowej sprzedaży avg_buy reset do aktualnej ceny
    (kolejny SELL dopiero po +15% od TERAZ, nie od starego avg)
  - last_buy_price poprawnie ustawiony po sell (cooldown -5%)
  - Minimalna kwota transakcji $0.50 (unikamy mikro-zleceń)
  - Spyder 6: brak while True przy bezpośrednim uruchomieniu,
    użyj run_once() do testu lub run_loop() do normalnej pracy

Uruchomienie w Spyder:
  - Kliknij Run (F5) — odpali się run_loop() przez CTRL+C aby zatrzymać
  - Aby przetestować jeden cykl: zmień if __name__ na run_once()
"""

import json
import logging
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Optional

# ── logging ────────────────────────────────────────────────────────────────────
Path("logs").mkdir(exist_ok=True)

# Unikamy duplikowania handlerów przy re-runach w Spyder
logger = logging.getLogger("btc_bot")
if not logger.handlers:
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s  %(message)s")
    fh = logging.FileHandler("logs/btc_bot.log", encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)

log = logger


# ── cena BTC z Binance (ccxt, bez klucza API) ──────────────────────────────────
#def get_btc_price() -> float:
#    """Pobiera aktualną cenę BTC/USDT z Binance przez ccxt."""
#    import ccxt
#    exchange = ccxt.binance()
#    ticker = exchange.fetch_ticker("BTC/USDT")
#    return float(ticker["last"])
def get_btc_price() -> float:
    import urllib.request
    import json

    url = "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT"
    with urllib.request.urlopen(url, timeout=5) as response:
        data = json.loads(response.read().decode())

    return float(data["price"])

# ── EMA liczona na żywo ────────────────────────────────────────────────────────
class LiveEMA:
    """
    Wykładnicza średnia krocząca liczona na bieżąco z napływających ticków.
    Pierwsze `period` próbek używa SMA jako wartości startowej.
    Kompatybilna z Pythonem 3.9+ (bez type hints X | Y).
    """

    def __init__(self, period: int = 20):
        self.period = period
        self.k = 2.0 / (period + 1)
        self._seed: deque = deque(maxlen=period)
        self.value: Optional[float] = None

    def update(self, price: float) -> Optional[float]:
        if self.value is None:
            self._seed.append(price)
            if len(self._seed) == self.period:
                self.value = sum(self._seed) / self.period
        else:
            self.value = price * self.k + self.value * (1.0 - self.k)
        return self.value

    def warmup_progress(self) -> str:
        if self.value is not None:
            return "gotowa"
        return f"{len(self._seed)}/{self.period}"


# ── dynamiczny position sizing ─────────────────────────────────────────────────
def calc_fraction(price: float,
                  ema: Optional[float],
                  action: str) -> tuple:
    """
    Zwraca (fraction, opis_str) dla akcji 'BUY' lub 'SELL'.
    Progi: <5% → 30%, 5-10% → 40%, >10% → 50%.
    """
    base, mid, high = 0.30, 0.40, 0.50

    if action == "BUY":
        if ema is None or ema <= price:
            return base, f"EMA ≤ cena → {int(base*100)}% gotówki"
        pct = (ema - price) / ema * 100.0
        if pct >= 10.0:
            return high, f"EMA wyżej o {pct:.1f}% → {int(high*100)}% gotówki 🔥"
        elif pct >= 5.0:
            return mid,  f"EMA wyżej o {pct:.1f}% → {int(mid*100)}% gotówki"
        else:
            return base, f"EMA wyżej o {pct:.1f}% → {int(base*100)}% gotówki"

    else:  # SELL
        if ema is None or price <= ema:
            return base, f"cena ≤ EMA → sprzedaj {int(base*100)}% pozycji"
        pct = (price - ema) / ema * 100.0
        if pct >= 10.0:
            return high, f"cena wyżej EMA o {pct:.1f}% → sprzedaj {int(high*100)}% 🔥"
        elif pct >= 5.0:
            return mid,  f"cena wyżej EMA o {pct:.1f}% → sprzedaj {int(mid*100)}%"
        else:
            return base, f"cena wyżej EMA o {pct:.1f}% → sprzedaj {int(base*100)}%"


# ── papierowy portfel ──────────────────────────────────────────────────────────
class PaperPortfolio:
    """
    Symuluje portfel bez prawdziwych pieniędzy.
    Poprawki bugów:
      - sell() resetuje avg_buy do aktualnej ceny po częściowej sprzedaży
      - last_buy_price ustawiany na current_price po sell (cooldown)
      - minimalna kwota transakcji MIN_TRADE_VALUE
    """

    MIN_TRADE_VALUE = 0.50   # $ — poniżej tej kwoty ignorujemy sygnał

    def __init__(self, cash: float):
        self.cash = cash
        self.btc = 0.0
        self.avg_buy_price = 0.0
        self.last_buy_price: Optional[float] = None
        self.last_sell_price: Optional[float] = None
        self.trades = []

    # ── BUY ───────────────────────────────────────────────────────────────────
    def buy(self, price: float, fraction: float) -> bool:
        spend = self.cash * fraction
        if spend < self.MIN_TRADE_VALUE:
            log.info(f"  ⚠️  Za mała kwota do kupna: ${spend:.2f}")
            return False

        qty = spend / price
        total = self.btc + qty
        self.avg_buy_price = (self.avg_buy_price * self.btc + price * qty) / total
        self.btc = total
        self.cash -= spend
        self.last_buy_price = price
        self.last_sell_price = None   # reset cooldown

        self._record("BUY", price, qty, spend)
        log.info(f"  ✅ BUY   {qty:.6f} BTC @ ${price:,.2f}  (wydano ${spend:,.2f})")
        log.info(f"     Avg: ${self.avg_buy_price:,.2f} | BTC: {self.btc:.6f} | Cash: ${self.cash:,.2f}")
        return True

    # ── SELL ──────────────────────────────────────────────────────────────────
    def sell(self, price: float, fraction: float) -> bool:
        qty = self.btc * fraction
        proceeds = qty * price
        if proceeds < self.MIN_TRADE_VALUE:
            log.info(f"  ⚠️  Za mała kwota do sprzedaży: ${proceeds:.2f}")
            return False

        pnl = (price - self.avg_buy_price) * qty
        self.btc -= qty
        self.cash += proceeds

        if self.btc < 1e-8:
            # Sprzedano całość
            self.btc = 0.0
            self.avg_buy_price = 0.0
            self.last_buy_price = price   # next BUY dopiero po -5% od tej ceny
        else:
            # Częściowa sprzedaż — reset avg_buy do aktualnej ceny
            # żeby kolejny SELL wymagał nowego +15% od TERAZ
            self.avg_buy_price = price
            self.last_buy_price = price

        self.last_sell_price = price

        self._record("SELL", price, qty, proceeds, pnl=pnl)
        emoji = "📈" if pnl >= 0 else "📉"
        log.info(f"  {emoji} SELL  {qty:.6f} BTC @ ${price:,.2f}  "
                 f"(otrzymano ${proceeds:,.2f}  P&L: ${pnl:+,.2f})")
        log.info(f"     Cash: ${self.cash:,.2f} | Pozostało BTC: {self.btc:.6f}")
        return True

    # ── helpers ───────────────────────────────────────────────────────────────
    def _record(self, action, price, qty, value, pnl=None):
        entry = {
            "time":   datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
            "action": action,
            "price":  round(price, 2),
            "qty":    round(qty, 8),
            "value":  round(value, 2),
        }
        if pnl is not None:
            entry["pnl"] = round(pnl, 2)
        self.trades.append(entry)
        with open("logs/trade_history.json", "w", encoding="utf-8") as f:
            json.dump(self.trades, f, indent=2)

    def portfolio_value(self, price: float) -> float:
        return self.cash + self.btc * price

    def status(self, price: float) -> str:
        pv = self.portfolio_value(price)
        unreal = (price - self.avg_buy_price) * self.btc if self.btc > 0 else 0.0
        return (
            f"  💼 Portfel: ${pv:,.2f} | "
            f"Cash: ${self.cash:,.2f} | "
            f"BTC: {self.btc:.6f} | "
            f"Niezrealizowany P&L: ${unreal:+,.2f}"
        )


# ── jeden cykl (przydatne w Spyder do testowania) ──────────────────────────────
def run_once(
    portfolio: PaperPortfolio,
    ema: LiveEMA,
    buy_drop_pct: float = 5.0,
    sell_rise_pct: float = 15.0,
):
    """Wykonuje jeden tick — przydatne w Spyder (F5 + ręczne wywoływanie)."""
    try:
        price = get_btc_price()
        ema_val = ema.update(price)
        now = datetime.utcnow().strftime("%H:%M:%S")

        ref = portfolio.last_buy_price or price
        buy_trigger  = ref * (1.0 - buy_drop_pct / 100.0)
        sell_trigger = (portfolio.avg_buy_price * (1.0 + sell_rise_pct / 100.0)
                        if portfolio.btc > 1e-8 else None)

        log.info(
            f"[{now}]  BTC: ${price:,.2f} | EMA-{ema.period}: "
            f"{f'${ema_val:,.2f}' if ema_val else ema.warmup_progress()} | "
            f"BUY@≤${buy_trigger:,.2f}"
            + (f" | SELL@≥${sell_trigger:,.2f}" if sell_trigger else " | (brak pozycji)")
        )

        if price <= buy_trigger and portfolio.cash > portfolio.MIN_TRADE_VALUE:
            frac, reason = calc_fraction(price, ema_val, "BUY")
            log.info(f"\n🔔 SYGNAŁ BUY!  {reason}")
            portfolio.buy(price, frac)

        elif (sell_trigger and price >= sell_trigger
              and portfolio.btc > 1e-8):
            frac, reason = calc_fraction(price, ema_val, "SELL")
            log.info(f"\n🔔 SYGNAŁ SELL! {reason}")
            portfolio.sell(price, frac)

        log.info(portfolio.status(price))

    except Exception as exc:
        log.error(f"Błąd w run_once: {exc}")


# ── główna pętla ───────────────────────────────────────────────────────────────
def run_loop(
    initial_cash: float   = 1000.0,
    buy_drop_pct: float   = 5.0,
    sell_rise_pct: float  = 15.0,   # <-- zmienione z 10% na 15%
    ema_period: int       = 20,
    check_interval: int   = 60,
):
    """
    Uruchamia bota w nieskończonej pętli.
    Zatrzymaj przez CTRL+C w konsoli Spydera lub w terminalu.
    """
    portfolio = PaperPortfolio(cash=initial_cash)
    ema = LiveEMA(period=ema_period)

    log.info("=" * 60)
    log.info("  BTC AutoTrader — PAPER TRADING  (SELL +15%)")
    log.info(f"  BUY gdy -{buy_drop_pct}% | SELL gdy +{sell_rise_pct}%")
    log.info(f"  EMA-{ema_period} position sizing (30/40/50%)")
    log.info(f"  Kapital startowy: ${initial_cash:,.2f}")
    log.info("=" * 60)

    # Pierwszy zakup
    try:
        price = get_btc_price()
        ema.update(price)
        log.info(f"\n📡 Start BTC: ${price:,.2f} — kupuję 30% na wejście")
        portfolio.buy(price, 0.30)
    except Exception as exc:
        log.error(f"Błąd na starcie: {exc}")
        return

    try:
        while True:
            time.sleep(check_interval)
            run_once(portfolio, ema, buy_drop_pct, sell_rise_pct)
    except KeyboardInterrupt:
        log.info("\n⏹  Bot zatrzymany przez użytkownika.")
        log.info(portfolio.status(get_btc_price()))


# ── uruchomienie ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    run_loop(
        initial_cash=1000.0,
        buy_drop_pct=5.0,
        sell_rise_pct=15.0,   # SELL gdy +15%
        ema_period=20,
        check_interval=60,    # sprawdzaj co 60 sekund
    )
