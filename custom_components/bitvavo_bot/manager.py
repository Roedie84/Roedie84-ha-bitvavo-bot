"""Regie: data ophalen, Lab draaien, status bijhouden."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .api import BitvavoError, BitvavoPublicClient
from .const import (
    CANDLE_MS,
    FINE_INTERVAL,
    INTERVAL_MS,
    CONF_HISTORY_DAYS,
    CONF_MARKET_COUNT,
    CONF_MARKETS,
    DATA_DIR,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_MARKET_COUNT,
    MIN_HISTORY_DAYS,
    DOMAIN,
    SIGNAL_UPDATE,
    STATUS_DOWNLOADING,
    STATUS_ERROR,
    STATUS_IDLE,
    VERDICT_NONE,
    VERDICT_RUNNING,
)
from .lab import FINE_DAYS, PREREG, run_fine, run_lab
from .store import Store
from .trader import Trader

_LOGGER = logging.getLogger(__name__)


def _iso(ms: int | None) -> str | None:
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


class BitvavoBotManager:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.client = BitvavoPublicClient(async_get_clientsession(hass))
        self.store = Store(hass.config.path(DATA_DIR))
        self.status = STATUS_IDLE
        self.progress = ""
        self.error: str | None = None
        self.markets: list[str] = list(entry.data.get(CONF_MARKETS, []))
        self.coverage: dict[str, dict] = {}
        self.report: dict | None = None
        self.lab_running = False
        self.ready = False  # pas waar als de opgeslagen stand is ingelezen
        self._lock = asyncio.Lock()
        self.fine_progress = ""  # v6: kwartierhistorie ophalen (los van de handel)
        self.trader = Trader(hass, self)

    # ------------------------------------------------------------ eigenschappen

    @property
    def total_candles(self) -> int:
        return sum(c["candles"] for c in self.coverage.values())

    @property
    def verdict(self) -> str:
        if self.lab_running:
            return VERDICT_RUNNING
        if not self.report:
            return VERDICT_NONE
        return self.report.get("oordeel", VERDICT_NONE)

    def _notify(self) -> None:
        async_dispatcher_send(self.hass, f"{SIGNAL_UPDATE}_{self.entry.entry_id}")

    notify = _notify

    def load_all_candles(self) -> dict[str, list]:
        return {m: self.store.load_candles(m) for m in self.markets}

    # ------------------------------------------------------------------ opstart

    async def async_start(self) -> None:
        """Laad wat er al is; haal ontbrekende data op en draai zo nodig het Lab."""
        self.report = await self.hass.async_add_executor_job(self.store.load_report)
        await self.trader.async_load()
        await self._refresh_coverage()
        self.ready = True
        if self.trader.resume_error:
            persistent_notification.async_create(
                self.hass,
                "Live handelen stond aan, maar kon na de herstart niet worden hervat: "
                f"{self.trader.resume_error}\n\nOpen live-posities worden nu niet bewaakt. "
                "Zet Live opnieuw aan of gebruik de noodstop.",
                title="Bitvavo Bot – live niet hervat",
                notification_id=f"{DOMAIN}_live_resume",
            )
        self._notify()
        await self.async_update_data()
        stale = self.report is None or self.report.get("preregistratie") != PREREG
        if stale and self.status == STATUS_IDLE and self.total_candles:
            if self.report is None:
                await self.async_run_lab()  # eerste keer: zonder uitslag valt er niets te handelen
            else:
                # de handel loopt door op de vorige uitslag; het nieuwe Lab draait ernaast
                self.entry.async_create_background_task(self.hass, self.async_run_lab(), f"{DOMAIN}_lab")
        await self.async_trade_cycle()

    async def async_hourly(self) -> None:
        await self.async_update_data()
        await self.async_trade_cycle()

    async def async_trade_cycle(self) -> None:
        if self.status != STATUS_IDLE or not self.report:
            return
        try:
            await self.trader.async_on_data()
        except Exception:  # noqa: BLE001 - een fout in de handel mag HA nooit onderuit halen
            _LOGGER.exception("Handelscyclus mislukt")

    async def _refresh_coverage(self) -> None:
        def _scan() -> dict[str, dict]:
            out = {}
            for market in self.markets:
                rows = self.store.load_candles(market)
                if rows:
                    out[market] = {
                        "candles": len(rows),
                        "van": _iso(int(rows[0][0])),
                        "tot": _iso(int(rows[-1][0])),
                    }
            return out

        self.coverage = await self.hass.async_add_executor_job(_scan)

    # --------------------------------------------------------------------- data

    async def async_update_data(self) -> None:
        async with self._lock:
            self.status, self.error = STATUS_DOWNLOADING, None
            self._notify()
            try:
                if not self.markets:
                    count = self.entry.options.get(
                        CONF_MARKET_COUNT, self.entry.data.get(CONF_MARKET_COUNT, DEFAULT_MARKET_COUNT)
                    )
                    self.markets = await self.client.top_eur_markets(int(count))
                    # Het universum ligt vanaf nu vast: anders verschuift de toets mee met de waan van de dag.
                    self.hass.config_entries.async_update_entry(
                        self.entry, data={**self.entry.data, CONF_MARKETS: self.markets}
                    )
                days = max(int(self.entry.data.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS)), MIN_HISTORY_DAYS)
                now_ms = int(time.time() * 1000)
                floor_ms = now_ms - days * 86_400_000
                meta = await self.hass.async_add_executor_job(self.store.load_json, "meta.json") or {}
                filled = meta.setdefault("historie_dagen", {})
                for idx, market in enumerate(self.markets, 1):
                    self.progress = f"{market} ({idx}/{len(self.markets)})"
                    self._notify()
                    existing = await self.hass.async_add_executor_job(self.store.load_candles, market)
                    rows: list = []
                    # oudere historie bijhalen (eenmalig per markt, bv. bij de stap van 2 naar 4 jaar)
                    if existing and filled.get(market, 0) < days and int(existing[0][0]) > floor_ms + CANDLE_MS:
                        rows += await self.client.candles(market, floor_ms, int(existing[0][0]))
                    since = int(existing[-1][0]) + CANDLE_MS if existing else floor_ms
                    if since + CANDLE_MS <= now_ms:
                        rows += await self.client.candles(market, since, now_ms)
                    if rows:
                        await self.hass.async_add_executor_job(self.store.merge_candles, market, rows)
                    filled[market] = days
                await self.hass.async_add_executor_job(self.store.save_json, "meta.json", meta)
                self.status = STATUS_IDLE
            except BitvavoError as err:
                _LOGGER.warning("Bitvavo-data ophalen mislukt: %s", err)
                self.status, self.error = STATUS_ERROR, str(err)
            finally:
                self.progress = ""
                await self._refresh_coverage()
                self._notify()

    async def async_update_fine(self) -> None:
        """v6: kwartiercandles (2 jaar) voor het Lab. Alleen bij een Lab-run, niet elk uur,
        en buiten de datavergrendeling: de handel wacht hier nooit op."""
        size = INTERVAL_MS[FINE_INTERVAL]
        now_ms = int(time.time() * 1000)
        floor_ms = now_ms - FINE_DAYS * 86_400_000
        for idx, market in enumerate(self.markets, 1):
            self.fine_progress = f"kwartierdata {market} ({idx}/{len(self.markets)})"
            self._notify()
            try:
                edges = await self.hass.async_add_executor_job(self.store.fine_edges, market, FINE_INTERVAL)
                rows: list = []
                if edges is None or edges[0] > floor_ms + size * 4:
                    rows += await self.client.candles(market, floor_ms, edges[0] if edges else now_ms, FINE_INTERVAL)
                if edges and edges[1] + size < now_ms:
                    rows += await self.client.candles(market, edges[1] + size, now_ms, FINE_INTERVAL)
                if rows:
                    await self.hass.async_add_executor_job(
                        self.store.merge_candles, market, rows, FINE_INTERVAL, floor_ms
                    )
            except BitvavoError as err:
                _LOGGER.warning("Kwartierdata %s ophalen mislukt: %s", market, err)
        self.fine_progress = ""
        self._notify()

    # ---------------------------------------------------------------- markten

    def resized_markets(self, ranked: list[str], count: int) -> list[str]:
        """Nieuwe marktenlijst: bestaande blijven (vaste volgorde), aangevuld op omzet.
        Bij verkleinen vallen alleen markten af zonder open positie of order."""
        current = list(self.markets)
        if count >= len(current):
            extra = [m for m in ranked if m not in current]
            return current + extra[: count - len(current)]
        busy = set()
        for e in self.trader.engines():
            busy |= {p["market"] for p in e.book["positions"]} | {o["market"] for o in e.book["orders"]}
        keep = current[:count]
        return keep + [m for m in current[count:] if m in busy]

    async def async_set_market_count(self, count: int) -> None:
        """Aantal markten wijzigen: lijst aanpassen, historie ophalen, Lab opnieuw, parameters opnieuw kiezen."""
        if count == len(self.markets):
            return
        try:
            ranked = await self.client.ranked_eur_markets()
        except BitvavoError as err:
            self.status, self.error = STATUS_ERROR, f"marktenlijst ophalen: {err}"
            self._notify()
            return
        new = self.resized_markets(ranked, count)
        if new == self.markets:
            return
        _LOGGER.info("Markten gewijzigd: %s -> %s", self.markets, new)
        self.markets = new
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, CONF_MARKETS: new})
        await self.async_update_data()
        if self.status != STATUS_IDLE:
            return
        await self.async_run_lab()
        # nieuwe set markten: parameters en houdbaarheid opnieuw bepalen
        if self.trader.plan:
            self.trader.plan["selected_at"] = 0
        self.trader.health = None
        await self.async_trade_cycle()

    # ---------------------------------------------------------------------- lab

    async def async_run_lab(self) -> None:
        if self.lab_running:
            return
        self.lab_running = True
        self._notify()
        try:

            def _work() -> dict:
                data = {
                    m: [tuple(r) for r in self.store.load_candles(m)] for m in self.markets
                }
                old = self.store.load_report()
                if old and old.get("preregistratie") != PREREG:
                    # de uitslag van een eerdere preregistratie blijft bewaard
                    self.store.save_json(f"lab_report_{old.get('preregistratie', 'oud')}.json", old)
                report = run_lab(data)
                report["gedraaid_op"] = datetime.now(timezone.utc).isoformat()
                report["oos_van"] = _iso(report.get("oos_van"))
                report["oos_tot"] = _iso(report.get("oos_tot"))
                self.store.save_report(report)
                return report

            self.report = await self.hass.async_add_executor_job(_work)
            self._announce()
            await self.async_update_fine()

            def _fine() -> dict:
                hour = {m: [tuple(r) for r in self.store.load_candles(m)] for m in self.markets}
                report = dict(self.report)
                fine = run_fine(
                    lambda m: self.store.load_candles(m, FINE_INTERVAL), hour, report["alpha_gecorrigeerd"]
                )
                fine["oos_van"], fine["oos_tot"] = _iso(fine["oos_van"]), _iso(fine["oos_tot"])
                report["kwartier"] = fine
                report["resultaten"] = sorted(
                    report["resultaten"] + fine["rijen"], key=lambda r: (not r["geslaagd"], -r["netto_pct"])
                )
                extra = [f"{r['strategie']} {r['tijdschaal']}" for r in fine["rijen"] if r["geslaagd"]]
                report["kandidaten"] = report["kandidaten"] + extra
                if extra:
                    report["oordeel"] = "kandidaat"
                self.store.save_report(report)
                return report

            self.report = await self.hass.async_add_executor_job(_fine)
            self._announce_fine()
        except Exception:  # noqa: BLE001 - het Lab mag HA nooit onderuit halen
            _LOGGER.exception("Lab-run mislukt")
        finally:
            self.lab_running = False
            self._notify()

    def _announce_fine(self) -> None:
        fine = (self.report or {}).get("kwartier") or {}
        if not fine.get("rijen"):
            return
        fmt = lambda r: (  # noqa: E731
            f"- {'✓' if r['geslaagd'] else '✕'} {r['naam']} {r['tijdschaal']}: "
            f"{r['netto_pct']:+.3f}% per trade, {r['trades']} trades, p = {r['p']}"
        )
        body = (
            f"Preregistratie v6, kwartierbars over 2 jaar ({fine['markten']} markten):\n"
            + "\n".join(fmt(r) for r in fine["rijen"])
            + "\n\nTer vergelijking, de uurstrategie over dezelfde periode:\n"
            + "\n".join(fmt(r) for r in fine.get("referentie", []))
            + "\n\nDeze varianten zijn eerst onderzoek: de bot stapt er niet zelf op over."
        )
        persistent_notification.async_create(
            self.hass, body, title="Bitvavo Bot – Lab v6 (kwartier)", notification_id=f"{DOMAIN}_lab_v6"
        )

    def _announce(self) -> None:
        r = self.report or {}
        if r.get("kandidaten"):
            body = "Kandidaat/kandidaten door de toets: **" + ", ".join(r["kandidaten"]) + "**."
        else:
            body = (
                "Geen enkele strategie haalt de vooraf vastgelegde drempel. "
                f"Beste: {r.get('beste')} met {r.get('beste_netto_pct')}% netto per trade."
            )
        body += f"\n\nKopen-en-vasthouden over dezelfde periode: {r.get('buy_hold_pct')}%."
        persistent_notification.async_create(
            self.hass, body, title="Bitvavo Bot – Lab-uitslag", notification_id=f"{DOMAIN}_lab"
        )
