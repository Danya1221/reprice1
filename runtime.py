"""Synchronization lifecycle for two supplier prices."""
import asyncio
import logging
import os
import re
import time
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from telethon import errors, utils

from config import Source
from price_history import price_day, record_prices

from prices import (
    FLAGS, ASIS, CPO, Item, clean, identity, iphone_model, sim_type, resolve_iphone_sim, physical_brand_label,
    physical_message_labels, published_page_order, product_block, render_blocks, select_items,
    display_title, marked_price, price_text, normalize_iphone_18_pro_max_color, offer_market_parts, samsung_watch_name,
    common_offer_title, offer_qualifier_suffix, order_offer_configuration,
    enrich_garmin_articles, garmin_article, samsung_a_model, samsung_a_offer_spelling, samsung_s_model,
    samsung_s_offer_spelling, samsung_charger_name,
    samsung_tab_name, huawei_offer_name, xiaomi_offer_name, XIAOMI_PRICE_BLOCKS,
)
from publisher import Publisher
from supplier import SupplierReader, resolve_input_peer
from supernova import FRESH_SECONDS, MAX_BYTES, parse_supernova
from supernova_auto import SupernovaAutoError, request_supernova_export

log = logging.getLogger(__name__)
SUPERNOVA_BOT = "@vodorod00bot"
MAX_SOURCE_SECONDS = 300
MIN_SYNC_GAP_SECONDS = 30


def deployed_revision():
    value = os.environ.get("RAILWAY_GIT_COMMIT_SHA", "").strip()
    return value[:7] if re.fullmatch(r"[0-9a-f]{7,40}", value, re.I) else ""


def sync_due(now, last_attempt, last_finished, interval):
    if not last_attempt:
        return True
    return now >= max(last_attempt + interval, last_finished + MIN_SYNC_GAP_SECONDS)


class LoginRequired(RuntimeError):
    pass


def is_open(settings, now=None):
    """Return whether the fixed daily start hour has been reached.

    There is intentionally no fixed closing hour. Publication closes only
    when every configured supplier explicitly reports closed.
    """
    now = now or datetime.now(timezone.utc)
    hour = now.astimezone(ZoneInfo(settings.timezone)).hour
    return hour >= settings.open_hour


def timestamp():
    return datetime.fromtimestamp(time.time(), timezone.utc).isoformat(timespec="seconds")


def macbook_neo_merge_key(item):
    """Match fully specified Neo listings only when every identifying field agrees."""
    if item.block != "MacBook / iMac" or item.accessory:
        return None
    title = FLAGS.sub("", clean(item.title)).casefold()
    title = re.sub(r"^\s*(?:apple\s+)?(?:macbook\s+)?", "", title)
    matchers = (
        re.compile(r"\bneo\s+13\b"),
        re.compile(r"\bm[a-z0-9]{3}\d\b"),
        re.compile(r"\ba18\s+pro\b"),
        re.compile(r"\b\d{1,2}\s*/\s*\d{3,4}\s*(?:gb|гб)?\b"),
        re.compile(r"\b(?:silver|indigo|blush|citrus)\b"),
    )
    parts = []
    for pattern in matchers:
        found = list(pattern.finditer(title))
        if len(found) != 1:
            return None
        part = re.sub(r"\s+|(?:gb|гб)$", "", found[0].group())
        parts.append(part)
        title = title[:found[0].start()] + " " + title[found[0].end():]
    if re.sub(r"[\s()\[\],.\-–—]+", "", title):
        return None
    flags = "".join(sorted(FLAGS.findall(item.title)))
    return identity(" ".join(parts) + flags, item.sim, item.currency)


def galaxy_book_descriptor(item):
    """Recognize exact Galaxy Book part numbers; reject unspecified extra notes."""
    if not item.block.startswith("Samsung") or item.accessory:
        return None
    title = FLAGS.sub("", clean(item.title)).casefold()
    prefix = re.match(r"^(?:samsung\s+)?galaxy\s+book\s+(6)(\s+pro)?\b", title)
    sku = re.search(r"\b(np\d{3}[a-z0-9]{2,})\s*[-–—]\s*([a-z0-9]{3,})\b", title)
    if not prefix or not sku:
        return None
    series = prefix.group(1) + (" pro" if prefix.group(2) else "")
    part = sku.group(1) + "-" + sku.group(2)
    title = title[:sku.start()] + " " + title[sku.end():]
    title = re.sub(r"^(?:samsung\s+)?galaxy\s+book\s+6(?:\s+pro)?\b", " ", title)
    patterns = (
        re.compile(r"\b(14|16)\s*[\"″]"),
        re.compile(r"\bcore\s+ultra\s+([57])\s*-\s*(\d{3})\b"),
        re.compile(r"\b(\d{1,2})\s*/\s*(\d{3,4}|[12]\s*tb)(?:\s*gb)?\b"),
        re.compile(r"\b(gray|grey|silver)\b"),
    )
    details = []
    for pattern in patterns:
        matches = list(pattern.finditer(title))
        if len(matches) > 1:
            return None
        if not matches:
            details.append(None)
            continue
        match = matches[0]
        details.append(re.sub(r"\s+", "", match.group()).replace("grey", "gray"))
        title = title[:match.start()] + " " + title[match.end():]
    if re.sub(r"[\s()\[\],.\-–—]+", "", title):
        return None
    if any(details) and not all(details):
        return None
    flags = "".join(sorted(FLAGS.findall(item.title)))
    key = identity("galaxy book " + series + " " + part + flags, item.sim, item.currency)
    return key, tuple(details) if all(details) else None


def merge_key(item, *, ignore_samsung_market=False):
    """Match supplier spellings for the same product variant."""
    title = common_offer_title(item.title, accessory=item.accessory)
    merge_sim = item.sim
    neo_key = macbook_neo_merge_key(item)
    if neo_key is not None:
        return neo_key
    if iphone_model(title) and not item.accessory:
        title = normalize_iphone_18_pro_max_color(title)
        title = re.sub(r"\bapple\s+(?=iphone\b)", "", title, flags=re.I)
        # Once the SIM variant is known, equivalent market offers are shown
        # as one row. Keep flags for unknown SIM variants rather than guessing.
        if item.sim != "unknown":
            title = FLAGS.sub("", title)
    if item.block.startswith("Samsung") and not item.accessory:
        bare, market_flags = offer_market_parts(title)
        bare = bare.replace("\ufe0f", "")
        flags = "".join(market_flags)
        bare = re.sub(r"^\s*(?:samsung\s+galaxy|galaxy)\b", "Samsung", bare, flags=re.I)
        bare = re.sub(r"^\s*(?=(?:z\s*)?(?:fold|flip)\s*\d)", "Samsung ", bare, flags=re.I)
        bare = re.sub(r"\bZ\s*(?=fold|flip)", "Z ", bare, flags=re.I)
        bare = re.sub(r"\b(S\d+)\s*plus\b", r"\1+", bare, flags=re.I)
        bare = re.sub(r"\b(fold|flip)\s*(\d+)\b", r"\1 \2", bare, flags=re.I)
        # Supplier shorthand A376/A576 denotes the model family, not storage.
        bare = re.sub(r"\bSamsung\s+A175\b", "Samsung A17 4G", bare, flags=re.I)
        bare = re.sub(r"\bSamsung\s+A376\b", "Samsung A37 5G", bare, flags=re.I)
        bare = re.sub(r"\bSamsung\s+A576\b", "Samsung A57 5G", bare, flags=re.I)
        if re.search(r"\bSamsung\s+A(?:37|57)\b", bare, re.I):
            bare = re.sub(r"\bgr[ae]y\s*green\b", "graygreen", bare, flags=re.I)
            bare = re.sub(r"\bic(?:e|y)\s*blue\b", "icyblue", bare, flags=re.I)
        if re.search(r"\bSamsung\s+A57\b", bare, re.I):
            bare = re.sub(r"\bdark[\s-]+blue\b", "navy", bare, flags=re.I)
        bare = samsung_a_offer_spelling(bare)
        bare = samsung_s_offer_spelling(bare, market_flags)
        # The Hong Kong S9420 supports two nano-SIMs as standard. On that
        # market, an explicit 2 SIM label describes the same Galaxy S26.
        if (samsung_s_model(bare) == (26, 0) and set(market_flags) == {"🇭🇰"}
                and item.sim == "dual" and not re.search(r"\bS\d{3}[A-Z0-9]+\b", bare, re.I)):
            bare = re.sub(r"\b(?:2x?|dual)\s*(?:nano\s*)?sim\b|две\s*sim", " ", bare, flags=re.I)
            merge_sim = "unknown"
        bare = re.sub(r"\bjet\s*black\b", "jetblack", bare, flags=re.I)
        # The currently listed Galaxy A18 is the LTE model; keep an explicit
        # 5G variant distinct if a supplier provides one.
        if re.search(r"\bSamsung\s+A18\b", bare, re.I):
            bare = re.sub(r"\b4\s*g\b|\blte\b", " ", bare, flags=re.I)
            if not re.search(r"\b5\s*g\b", bare, re.I):
                bare = re.sub(r"\b(?:light\s+)?blue\b|\bсини(?:й|я|е)\b", "light blue", bare, flags=re.I)
        if re.search(r"\bSamsung\s+A07s\b", bare, re.I):
            bare = re.sub(r"\b(?:light\s+)?violet\b", "light violet", bare, flags=re.I)
        # Samsung lists the Russian A08 in blue, silver and green; suppliers
        # also call its blue version Dark Blue or Navy. Limit this mapping to
        # this model so distinct shades of other Samsung devices stay separate.
        if re.search(r"\bSamsung\s+A08\b", bare, re.I):
            bare = re.sub(r"\b(?:dark[\s-]+blue|navy|blue)\b", "dark blue", bare, flags=re.I)
        bare = samsung_tab_name(samsung_charger_name(samsung_watch_name(bare)))
        title = bare if ignore_samsung_market else bare + " " + flags
    if item.block == "Huawei" and not item.accessory:
        title = huawei_offer_name(title)
    if item.block in XIAOMI_PRICE_BLOCKS and not item.accessory:
        title = xiaomi_offer_name(title)
    if iphone_model(title) and item.sim != "unknown" and sim_type(title) == item.sim:
        title = re.sub(r"\be[\s-]+sim\b", "esim", title, flags=re.I)
        patterns = {
            "hybrid": r"\b(?:(?:1\s*)?(?:nano\s*)?sim\s*(?:\+|/|&|and|и)\s*esim|esim\s*(?:\+|/|&|and|и)\s*(?:1\s*)?(?:nano\s*)?sim)\b",
            "dual": r"\b(?:(?:2|dual)\s*(?:nano\s*)?sim|две\s*sim|2x\s*sim)\b",
            "esim": r"\b(?:esim|есим)\b",
            "sim": r"\b(?:physical\s*sim|физическ\w*\s*sim|(?:1\s*)?(?:nano\s*)?sim)\b",
        }
        title = re.sub(patterns[item.sim], " ", title, flags=re.I)
        title = re.sub(r"\(\s*\)", " ", title)
        title = order_offer_configuration(clean(title))
    # The public SIM section combines supplier labels "SIM" and "SIM+eSIM";
    # keep eSIM-only and two-physical-SIM variants separate.
    if iphone_model(title) and item.sim in {"sim", "hybrid"}:
        merge_sim = "hybrid"
    # The condition can be on the row or inherited from its section.  Its
    # qualifier below preserves it, so the spelling need not duplicate it.
    if item.block == "ASIS":
        title = ASIS.sub(" ", title)
    elif item.block == "CPO":
        title = CPO.sub(" ", title)
    return identity(title, merge_sim, item.currency) + offer_qualifier_suffix(item)


def conflicting_galaxy_book_keys(items):
    specifications = {}
    for item in items:
        book = galaxy_book_descriptor(item)
        if book and book[1] is not None:
            specifications.setdefault(book[0], set()).add(book[1])
    return {key for key, values in specifications.items() if len(values) > 1}


def comparison_key(item, conflicted_books):
    book = galaxy_book_descriptor(item)
    return book[0] if book and book[0] not in conflicted_books else merge_key(item)


def merge_lowest(sources, conflicted_books=None):
    """Same full variant across suppliers -> lower purchase price wins."""
    items = enrich_garmin_articles([resolve_iphone_sim(item) for group in sources for item in group or []])
    conflicted = conflicting_galaxy_book_keys(items) | (conflicted_books or set())
    merged = OrderedDict()
    detailed = {}
    for item in items:
        book = galaxy_book_descriptor(item)
        use_book = book is not None and book[0] not in conflicted
        key = book[0] if use_book else merge_key(item)
        current = merged.get(key)
        if current is None:
            merged[key] = item
            detailed[key] = bool(use_book and book[1] is not None)
            continue
        if use_book and book[1] is not None and not detailed[key]:
            # Preserve the richer verified description while using the best price.
            merged[key] = replace(
                item, price=min(item.price, current.price),
                from_hi=(item.price <= current.price and item.from_hi
                         or current.price <= item.price and current.from_hi),
            )
            detailed[key] = True
        elif item.price < current.price:
            merged[key] = replace(current, price=item.price, from_hi=item.from_hi) if use_book and detailed[key] else item
        elif item.price == current.price and item.from_hi and not current.from_hi:
            merged[key] = replace(current, from_hi=True)
    return list(merged.values())


SAMSUNG_PROTECTED_MARKETS = {"🇭🇰", "🇨🇳", "🇰🇿"}


def select_samsung_regions(items):
    """Keep the cheapest offer, with regional exceptions outside Galaxy A.

    Compare only otherwise-identical descriptions; never strip condition,
    configuration, colour, SIM, or currency from the comparison key.
    """
    protected = SAMSUNG_PROTECTED_MARKETS | {"explicit-rst"}
    rst_marker = re.compile(r"(?<!\w)(?:рст|pct|rst|ростест)(?!\w)", re.I)
    groups = OrderedDict()
    keep = set()
    for index, item in enumerate(items):
        if not item.block.startswith("Samsung") or item.accessory:
            keep.add(index)
            continue
        _, market_flags = offer_market_parts(item.title)
        # Galaxy A shows one price per configuration across supplier markets.
        # An explicit RST variant remains distinguishable as such.
        a_series = samsung_a_model(item.title) is not None
        regions = set() if a_series else set(market_flags)
        if rst_marker.search(item.title):
            regions.add("explicit-rst")
        comparison_title = rst_marker.sub("", item.title)
        if a_series:
            # Match the copyable name so hidden supplier details do not
            # split equivalent offers by region. "Arabic" is a market note.
            comparison_title, flags = offer_market_parts(display_title(replace(item, title=comparison_title)))
            comparison_title = re.sub(r"\s+arabic\s*$", "", comparison_title, flags=re.I)
            comparison_title = " ".join([comparison_title, *flags])
        key = merge_key(replace(item, title=comparison_title), ignore_samsung_market=True)
        groups.setdefault(key, []).append((index, item, regions))
    for group in groups.values():
        # At equal price prefer a protected region, avoiding an extra row.
        chosen = min(group, key=lambda row: (row[1].price, not bool(row[2] & protected), row[0]))
        keep.add(chosen[0])
        for region in protected:
            matches = [row for row in group if region in row[2]]
            if matches:
                keep.add(min(matches, key=lambda row: (row[1].price, row[0]))[0])
    return [item for index, item in enumerate(items) if index in keep]


def public_offer_key(item):
    title, markets = offer_market_parts(display_title(item))
    markets = set(markets)
    sim = item.sim
    if iphone_model(item.title) and not item.accessory:
        if sim == "unknown":
            markets.update(offer_market_parts(item.title)[1])
        else:
            markets.clear()
        if sim in {"sim", "hybrid"}:
            sim = "hybrid"
    elif item.block.startswith("Samsung") and not item.accessory:
        markets.intersection_update(SAMSUNG_PROTECTED_MARKETS if not samsung_a_model(item.title) else ())
    elif (item.accessory or item.block in {"MacBook / iMac", "Nintendo", "PlayStation", "Xbox"}
          or re.search(r"\b(?:Power Adapter|Charger|зарядн\w*\s+устройств\w*)\b", title, re.I)):
        # Keyboard, console and plug variants can depend on the market.
        pass
    elif item.block in {"Dyson", "Miele"} and not re.search(r"\b(?:вилка|plug)\b", title, re.I):
        pass  # Keep market information for appliances with unspecified plugs.
    else:
        markets.intersection_update({"🇨🇳"})
    return identity(title + " " + "".join(sorted(markets)), sim, item.currency) + offer_qualifier_suffix(item)


def unique_public_offers(items, request_keys, prefer_hi=False):
    """Publish one lowest available price per normalized product variant."""
    rows = {}
    for item in items:
        key = public_offer_key(item)
        rank = (item.key in request_keys, item.price)
        previous = rows.get(key)
        if previous is None or rank < previous[0]:
            rows[key] = (rank, item)
        elif prefer_hi and rank == previous[0] and item.from_hi and not previous[1].from_hi:
            rows[key] = (rank, item)
    return [item for _, item in rows.values()]


class SyncService:
    def __init__(self, client, settings, state):
        self.client = client
        self.settings = settings
        self.state = state
        self.base_sources = tuple(settings.sources)
        self._load_channel_sources()
        self.clients = {}
        self.reader_groups = {
            1: [SupplierReader(client, settings, source) for source in self._slot_sources(1)]
        }
        self.readers = self.reader_groups[1]  # backward-compatible primary readers
        if client is not None:
            self.clients[1] = client
        self.publisher = Publisher(client, settings.target, state, settings)
        self.lock = asyncio.Lock()
        self.supernova_lock = asyncio.Lock()
        self.supernova_refresh_task = None
        self.supernova_refresh_dirty = False
        self.sync_phase = ""
        self.sync_started_at = 0.0
        self.wake = asyncio.Event()
        self.stop_event = asyncio.Event()
        self.busy = False
        self.last_attempt = 0.0
        self.last_finished = 0.0
        self.retry_after = 0.0
        self.ready = client is not None
        self.startup_error = None
        self.account_errors = {}
        self.reload_requested = False
        self.supernova_verified_account = None
        self.supernova_last_view = None
        self.supernova_retry_at = 0.0
        self.supernova_auto_task = None
        self.supernova_wake = asyncio.Event()

    def price_day(self, observed=None):
        return price_day(self.settings.timezone, time.time() if observed is None else observed)

    async def hide_previous_price_day(self):
        published = self.state.get("published_price_sources") or {}
        pending_day = self.state.get("publishing_price_day")
        published_day = pending_day or published.get("day")
        if (self.state.get("published") and (pending_day or self.state.get("published_items") != 0)
                and published_day != self.price_day()):
            log.info("Скрываю цены предыдущей версии прайса перед обновлением")
            await self.publisher.hide_existing()
            self.state.update({"published_items": 0, "publishing_price_day": None,
                               "published_price_sources": {"time": timestamp(), "rows": []}})

    def supernova_items(self, now=None):
        now = time.time() if now is None else now
        settings = self.state.get("supernova_settings", {})
        snapshot = self.state.get("supernova_snapshot", {})
        if (snapshot.get("bot") != SUPERNOVA_BOT or not settings.get("enabled") or snapshot.get("slot") != settings.get("slot")
                or not self.supernova_verified_account
                or snapshot.get("account_id") != self.supernova_verified_account):
            return []
        return [Item.from_dict(row["item"]) for row in snapshot.get("offers", [])
                if 0 <= now - row.get("seen", 0) <= FRESH_SECONDS
                and self.price_day(row.get("seen", 0)) == self.price_day(now)]

    def supernova_expired_items(self, now=None):
        now = time.time() if now is None else now
        settings = self.state.get("supernova_settings", {})
        snapshot = self.state.get("supernova_snapshot", {})
        if (snapshot.get("bot") != SUPERNOVA_BOT or not settings.get("enabled") or snapshot.get("slot") != settings.get("slot")
                or (self.supernova_verified_account and snapshot.get("account_id") != self.supernova_verified_account)):
            return []
        return [Item.from_dict(row["item"]) for row in snapshot.get("offers", [])
                if (now >= row.get("seen", 0) and self.price_day(row.get("seen", 0)) == self.price_day(now) and
                    (not self.supernova_verified_account or now - row.get("seen", 0) > FRESH_SECONDS))]

    async def configure_supernova(self, slot=None):
        if slot is not None and slot not in (1, 2):
            raise ValueError("Выбери аккаунт 1 или 2")
        async with self.supernova_lock:
            previous = self.state.get("supernova_settings", {})
            if slot is not None and (slot not in self.clients or not self.account_configured(slot)):
                raise ValueError(f"Сначала подключи Telegram-аккаунт {slot} через /login {slot}")
            self.state.set("supernova_settings", {"enabled": slot is not None, "slot": slot})
            if previous.get("slot") != slot:
                self.state.set("supernova_auto", {"enabled": slot is not None, "slot": slot, "next_attempt": 0})
            self.supernova_verified_account = None
            self.supernova_last_view = None
            self.wake.set()
        if previous.get("slot") != slot:
            await self.cancel_supernova_export()
        if previous.get("enabled") and previous.get("slot") != slot and self.ready and self.enabled() and self.state.get("sources", {}):
            await self.request_supernova_refresh()

    def supernova_working_time(self, now=None):
        now = now or datetime.now(timezone.utc)
        local = now.astimezone(ZoneInfo(self.settings.timezone))
        return self.settings.open_hour <= local.hour < self.settings.close_hour

    async def set_supernova_auto(self, enabled):
        config = self.state.get("supernova_settings", {})
        slot = config.get("slot")
        if enabled and (not config.get("enabled") or slot not in self.clients):
            raise ValueError("Сначала выбери подключённый аккаунт Supernova")
        current = self.state.get("supernova_auto", {})
        if not enabled:
            status = "Автообновление остановлено"
        elif current.get("error"):
            status = "Ошибка обновления"
        elif self.supernova_auto_task and not self.supernova_auto_task.done():
            status = current.get("status", "Запрос запущен")
        else:
            status = "Автообновление включено"
        self.state.set("supernova_auto", {**current, "enabled": bool(enabled), "slot": slot,
                                        "next_attempt": current.get("next_attempt", 0), "status": status})
        if not enabled:
            await self.cancel_supernova_export()
        elif self.ready and self.enabled() and self.supernova_working_time():
            self.start_supernova_export()

    async def cancel_supernova_export(self):
        task = self.supernova_auto_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.supernova_auto_task = None

    def start_supernova_export(self, force=False):
        config = self.state.get("supernova_settings", {})
        slot = config.get("slot")
        if not config.get("enabled") or slot not in self.clients or not self.ready:
            raise ValueError("Сначала подключи Telegram-аккаунт Supernova")
        if not self.enabled():
            raise ValueError("Сначала запусти синхронизацию")
        if time.monotonic() < self.supernova_retry_at:
            if force:
                raise ValueError("Telegram попросил подождать перед следующим запросом")
            return False
        if self.supernova_auto_task and not self.supernova_auto_task.done():
            return False
        auto = self.state.get("supernova_auto", {})
        if force and time.time() - auto.get("last_attempt", 0) < 60:
            raise ValueError("Подожди минуту перед повторным запросом")
        if not force and (not auto.get("enabled") or auto.get("slot") != slot or not self.supernova_working_time()
                          or time.time() < auto.get("next_attempt", 0)):
            return False
        started = time.time()
        self.state.set("supernova_auto", {**auto, "slot": slot, "last_attempt": started,
                                        "next_attempt": started + 300, "status": "Запрос запущен", "error": ""})
        self.supernova_auto_task = asyncio.create_task(self._perform_supernova_export(slot), name="supernova-export")
        return True

    async def _perform_supernova_export(self, slot):
        stage = "Проверяю аккаунт"

        def set_stage(value):
            nonlocal stage
            stage = value
            current = self.state.get("supernova_auto", {})
            if current.get("slot") == slot:
                self.state.set("supernova_auto", {**current, "status": value})

        try:
            set_stage(stage)
            client = self.clients.get(slot)
            if client is None:
                raise SupernovaAutoError("Выбранный Telegram-аккаунт отключён")
            me = await asyncio.wait_for(client.get_me(), timeout=15)
            set_stage("Подключаюсь к боту Supernova")
            peer = await asyncio.wait_for(client.get_entity(SUPERNOVA_BOT), timeout=15)
            if not getattr(peer, "bot", False) or not getattr(me, "id", None):
                raise SupernovaAutoError("Не удалось проверить аккаунт и бота Supernova")
            set_stage("Проверяю чат Supernova")
            before = await asyncio.wait_for(client.get_messages(peer, limit=1), timeout=15)
            baseline = max((message.id for message in before), default=0)
            async def wait_for_delivery():
                while True:
                    config = self.state.get("supernova_settings", {})
                    if not config.get("enabled") or config.get("slot") != slot or self.clients.get(slot) is not client:
                        raise SupernovaAutoError("Аккаунт Supernova изменился во время запроса")
                    snapshot = self.state.get("supernova_snapshot", {})
                    if (snapshot.get("bot") == SUPERNOVA_BOT and snapshot.get("slot") == slot and snapshot.get("account_id") == me.id
                            and snapshot.get("message_id", 0) > baseline):
                        return
                    self.supernova_wake.set()
                    await asyncio.sleep(5)

            # Telegram's webview request is valid without prolongation for less
            # than one minute; the separate reader checks the chat every 30 sec.
            await asyncio.wait_for(request_supernova_export(client, peer, wait_for_delivery, set_stage), timeout=55)
            now = time.time()
            current = self.state.get("supernova_auto", {})
            self.state.set("supernova_auto", {**current, "last_success": now,
                                            "next_attempt": now + 480,
                                            "status": "Excel получен и прочитан", "error": ""})
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Do not log arbitrary exception text: webview URLs contain initData.
            log.warning("Автообновление Supernova не завершено: %s", type(exc).__name__)
            if isinstance(exc, errors.FloodWaitError):
                message = f"Telegram просит подождать {exc.seconds} сек."
                delay = max(300, exc.seconds + 1)
            elif isinstance(exc, asyncio.TimeoutError):
                message = f"Превышено время ожидания. Этап: {stage}"
                delay = 300
            else:
                detail = str(exc) if isinstance(exc, SupernovaAutoError) else type(exc).__name__
                message = f"{stage}: {detail}"
                delay = 300
            current = self.state.get("supernova_auto", {})
            self.state.set("supernova_auto", {**current, "status": "Ошибка обновления", "error": message[:240],
                                            "next_attempt": time.time() + delay})

    async def poll_supernova(self):
        config = self.state.get("supernova_settings", {})
        slot = config.get("slot")
        if not config.get("enabled") or slot not in (1, 2):
            return
        if time.monotonic() < self.supernova_retry_at:
            return
        client = self.clients.get(slot)
        if client is None:
            self.supernova_verified_account = None
            return
        account_id = None
        try:
            me = await client.get_me()
            account_id = getattr(me, "id", None)
            if not account_id or getattr(me, "bot", False):
                raise ValueError("Подключённый аккаунт не является пользовательским")
            self.supernova_verified_account = account_id
            peer = await client.get_entity(SUPERNOVA_BOT)
            if not getattr(peer, "bot", False):
                raise ValueError("Supernova не является Telegram-ботом")
            messages = await client.get_messages(peer, limit=100)
            now = time.time()
            candidate = next((m for m in messages
                              if not getattr(m, "out", False) and not getattr(m, "fwd_from", None)
                              and getattr(m, "sender_id", None) == peer.id
                              and getattr(m, "file", None) is not None
                              and (getattr(m.file, "name", "") or "").casefold().endswith(".xlsx")), None)
            snapshot = self.state.get("supernova_snapshot", {})
            if candidate is not None:
                observed = candidate.date.timestamp()
                same_account = (snapshot.get("bot") == SUPERNOVA_BOT and snapshot.get("account_id") == account_id and snapshot.get("slot") == slot)
                if (0 <= now - observed <= FRESH_SECONDS
                        and (not same_account or candidate.id > snapshot.get("message_id", 0))):
                    size = getattr(candidate.file, "size", None)
                    if not size or size > MAX_BYTES:
                        raise ValueError("Excel Supernova пуст или больше 5 МБ")
                    payload = await client.download_media(candidate, file=bytes)
                    try:
                        items, unavailable = await asyncio.to_thread(parse_supernova, payload)
                    except ValueError as exc:
                        detail = f"Supernova XLSX: {exc}"
                        if self.state.get("supernova_error", "") != f"ValueError: {exc}":
                            log.warning("%s", detail)
                        raise
                    async with self.supernova_lock:
                        if self.state.get("supernova_settings", {}) != config:
                            return
                        now = time.time()
                        snapshot = self.state.get("supernova_snapshot", {})
                        same_account = (snapshot.get("bot") == SUPERNOVA_BOT and snapshot.get("account_id") == account_id and snapshot.get("slot") == slot)
                        if not 0 <= now - observed <= FRESH_SECONDS or (same_account and candidate.id <= snapshot.get("message_id", 0)):
                            return
                        # No declared total is present: keep omitted rows in history;
                        # expired offers remain visible as "По запросу".
                        prior = snapshot.get("offers", []) if same_account else []
                        offers = {Item.from_dict(row["item"]).key: row for row in prior}
                        for key in unavailable:
                            offers.pop(key, None)
                        for item in items:
                            offers[item.key] = {"item": item.to_dict(), "seen": observed}
                        record_prices(
                            self.state, self.price_day(observed), f"supernova:{slot}:{account_id}",
                            f"Supernova · аккаунт {slot}", items, observed,
                        )
                        self.state.set("supernova_snapshot", {"bot": SUPERNOVA_BOT, "slot": slot, "account_id": account_id,
                                       "message_id": candidate.id, "file_time": observed,
                                       "offers": list(offers.values()), "count": len(items)})
                        self.state.set("supernova_error", "")
        except Exception as exc:
            if not account_id:
                self.supernova_verified_account = None
            if isinstance(exc, errors.FloodWaitError):
                self.supernova_retry_at = time.monotonic() + exc.seconds + 1
            log.warning("Ошибка чтения Supernova: %s", type(exc).__name__)
            message = f"{type(exc).__name__}: {exc}"[:400]
            if self.state.get("supernova_error", "") != message:
                self.state.set("supernova_error", message)
        items = self.supernova_items()
        expired = self.supernova_expired_items()
        view = (tuple(sorted((item.key, str(item.price)) for item in items)),
                tuple(sorted(item.key for item in expired)))
        if self.supernova_last_view != view:
            self.supernova_last_view = view
            source_statuses = self._cached_source_statuses(self.state.get("sources", {}))
            within_hours = is_open(self.settings) or self._both_fresh_open(source_statuses)
            if self.ready and self.enabled() and within_hours and (items or expired):
                try:
                    await self.request_supernova_refresh()
                except Exception as exc:
                    self.supernova_last_view = None
                    log.warning("Не удалось обновить прайс Supernova: %s", type(exc).__name__)

    async def request_supernova_refresh(self):
        # Persist the workbook immediately; publishing can wait for a running sync.
        if not self.lock.locked() and not (self.supernova_refresh_task and not self.supernova_refresh_task.done()):
            await self.refresh_format()
            return
        self.supernova_refresh_dirty = True
        if not self.supernova_refresh_task or self.supernova_refresh_task.done():
            self.supernova_refresh_task = asyncio.create_task(self._refresh_supernova_when_free())

    async def _refresh_supernova_when_free(self):
        try:
            while self.supernova_refresh_dirty:
                self.supernova_refresh_dirty = False
                await self.refresh_format()
        except Exception as exc:
            self.supernova_last_view = None
            log.warning("Не удалось обновить прайс Supernova: %s", type(exc).__name__)

    def sync_progress(self):
        if not self.busy:
            return "Подготовка обновления"
        elapsed = max(0, int(time.monotonic() - self.sync_started_at))
        return f"{self.sync_phase}; прошло {elapsed // 60} мин. {elapsed % 60} сек."

    def _load_channel_sources(self):
        self.channel_sources = {1: [], 2: []}
        self.channel_visibility = {}
        self.channel_exclude_iphone = {}
        for item in self.state.get("supplier_channels", []):
            if not isinstance(item, dict) or not item.get("peer") or not item.get("title"):
                continue
            # Previously saved channels belong to account 1 for compatibility.
            slot = item.get("slot", 1)
            if slot not in (1, 2):
                slot = 1
            source = Source(item["peer"], mode="feed", label="Канал: " + item["title"],
                            read_captions=item.get("read_captions", False) is True)
            self.channel_sources[slot].append(source)
            self.channel_visibility[(slot, str(source.peer))] = item.get("visible", True) is not False
            self.channel_exclude_iphone[str(source.peer)] = item.get("exclude_iphone", str(item["title"]).strip().casefold() == "прайс")
        self.settings.sources = self.base_sources + tuple(
            source for slot in (1, 2) for source in self.channel_sources[slot]
        )

    def _replace_channel_readers(self):
        for slot in (1, 2):
            if slot == 2 and slot not in self.reader_groups and slot not in self.clients:
                continue
            previous = {reader.source: reader for reader in self.reader_groups.get(slot, [])}
            client = self.clients.get(slot)
            readers = [previous.get(source) or SupplierReader(client, self.settings, source)
                       for source in self._slot_sources(slot)]
            self.reader_groups[slot] = readers
            if slot == 1:
                self.readers = readers
        self.last_attempt = 0
        self.wake.set()

    async def list_available_supplier_channels(self, slot=1, on_progress=None):
        """Show broadcast channels visible to the selected Telegram account."""
        slot = int(slot)
        if slot not in (1, 2):
            raise ValueError("Неизвестный Telegram-аккаунт")
        client = self.clients.get(slot)
        if client is None or (slot == 1 and not self.ready):
            raise ValueError(f"Сначала подключи Telegram-аккаунт {slot} через /login {slot}")
        if not await self.connect_account(slot):
            raise LoginRequired(f"Аккаунт {slot} недоступен. Выполни /login {slot}")
        me = await client.get_me()
        account_name = (
            "@" + me.username if getattr(me, "username", None)
            else " ".join(filter(None, (
                getattr(me, "first_name", None), getattr(me, "last_name", None)
            ))) or "аккаунт 1"
        )
        available = []
        async for dialog in client.iter_dialogs(limit=None):
            entity = dialog.entity
            if getattr(entity, "broadcast", False):
                available.append({
                    "id": utils.get_peer_id(entity),
                    "title": str(getattr(entity, "title", "") or dialog.name or "Без названия"),
                })
                if on_progress and len(available) % 8 == 0:
                    await on_progress(account_name, list(available))
        if not on_progress:
            available.sort(key=lambda item: item["title"].casefold())
        return account_name, available

    async def add_supplier_channel(self, value, slot=1):
        slot = int(slot)
        if slot not in (1, 2):
            raise ValueError("Неизвестный Telegram-аккаунт")
        async with self.lock:
            client = self.clients.get(slot)
            if not client or (slot == 1 and not self.ready):
                raise ValueError(f"Сначала подключи Telegram-аккаунт {slot} через /login {slot}")
            if not await self.connect_account(slot):
                raise LoginRequired(f"Аккаунт {slot} недоступен. Выполни /login {slot}")
            resolved = await resolve_input_peer(client, value, label="Канал", expected="channel")
            entity = await client.get_entity(resolved)
            if not getattr(entity, "broadcast", False):
                raise ValueError("Это не канал. Выбери именно канал с прайсом")
            await client.get_messages(resolved, limit=1)
            channel_id = utils.get_peer_id(resolved)
            username = (getattr(entity, "username", None) or "").casefold()
            channels = self.state.get("supplier_channels", [])
            if any(str(item.get("id", item.get("peer"))) == str(channel_id) for item in channels):
                raise ValueError("Этот канал уже добавлен как источник")
            for source in self.settings.sources:
                current = str(source.peer).strip().lower().lstrip("@")
                if current == str(channel_id) or (username and current in {username, "https://t.me/" + username, "t.me/" + username}):
                    raise ValueError("Этот канал уже добавлен как источник")
            title = str(getattr(entity, "title", "") or username or channel_id)[:100]
            # Public usernames can be resolved again after a StringSession restart,
            # even when the account is not subscribed and the dialog cache is empty.
            peer = "@" + username if username else channel_id
            channels.append({"peer": peer, "id": channel_id, "title": title, "slot": slot})
            self.state.set("supplier_channels", channels)
            self._load_channel_sources()
            self._replace_channel_readers()
            return title

    def source_visible(self, source, slot=1):
        """Dynamic sources are always read, but can be excluded from publication."""
        return self.channel_visibility.get((int(slot), str(source.peer)), True)

    async def set_supplier_channel_visibility(self, peer, slot=1, visible=True):
        slot = int(slot)
        if slot not in (1, 2):
            raise ValueError("Неизвестный Telegram-аккаунт")
        async with self.lock:
            channels = self.state.get("supplier_channels", [])
            match = next((item for item in channels if str(item.get("peer")) == str(peer)
                          and item.get("slot", 1) == slot), None)
            if match is None:
                raise ValueError("Канал не найден")
            match["visible"] = bool(visible)
            self.state.set("supplier_channels", channels)
            self._load_channel_sources()
        # Refresh from cached prices without a new Telegram request.
        # Do not lock recursively: refresh_format acquires the same lock.
        if self.ready:
            await self.refresh_format()
        return bool(visible)

    async def set_supplier_channel_captions(self, peer, slot=1, enabled=False):
        """Opt in to parsing caption text; photos/videos themselves stay unread."""
        slot = int(slot)
        if slot not in (1, 2):
            raise ValueError("Неизвестный Telegram-аккаунт")
        async with self.lock:
            channels = self.state.get("supplier_channels", [])
            match = next((item for item in channels if str(item.get("peer")) == str(peer)
                          and item.get("slot", 1) == slot), None)
            if match is None:
                raise ValueError("Канал не найден")
            match["read_captions"] = bool(enabled)
            self.state.set("supplier_channels", channels)
            self._load_channel_sources()
            self._replace_channel_readers()
            # This is a parser change, not a publication-only toggle.
            # Full Telegram feed must be read again; cached items cannot help.
        return bool(enabled)

    async def set_supplier_channel_iphone_filter(self, peer, slot=1, enabled=True):
        async with self.lock:
            channels = self.state.get("supplier_channels", [])
            match = next((item for item in channels if str(item.get("peer")) == str(peer)
                          and item.get("slot", 1) == int(slot)), None)
            if match is None:
                raise ValueError("Канал не найден")
            match["exclude_iphone"] = bool(enabled)
            self.state.set("supplier_channels", channels)
            self._load_channel_sources()
            self.last_attempt = 0
            self.wake.set()
        if self.ready:
            await self.refresh_format()
        return bool(enabled)

    async def remove_supplier_channel(self, peer, slot=1):
        slot = int(slot)
        if slot not in (1, 2):
            raise ValueError("Неизвестный Telegram-аккаунт")
        async with self.lock:
            channels = self.state.get("supplier_channels", [])
            remaining = [item for item in channels
                         if not (str(item.get("peer")) == str(peer) and item.get("slot", 1) == slot)]
            if len(remaining) == len(channels):
                raise ValueError("Канал уже удалён")
            self.state.set("supplier_channels", remaining)
            self._load_channel_sources()
            self._replace_channel_readers()

    def _slot_sources(self, slot):
        if int(slot) == 1:
            return self.base_sources + tuple(self.channel_sources[1])
        # Preserve the second account's independent HI comparison; other
        # predefined suppliers remain on account 1. Dynamic channels are
        # read only by the account explicitly selected when adding them.
        if int(slot) == 2:
            return self.base_sources[:1] + tuple(self.channel_sources[2])
        raise ValueError("Неизвестный Telegram-аккаунт")

    def attach_client(self, client, slot=1):
        slot = int(slot)
        if (self.state.get("supernova_settings", {}).get("slot") == slot
                and self.clients.get(slot) is not client):
            self.supernova_verified_account = None
        sources = self._slot_sources(slot)
        readers = self.reader_groups.get(slot)
        if readers is None or tuple(reader.source for reader in readers) != tuple(sources):
            readers = [SupplierReader(client, self.settings, source) for source in sources]
            self.reader_groups[slot] = readers
        else:
            for reader in readers:
                reader.client = client
                reader.entity = None

        if client is None:
            if self.state.get("supernova_settings", {}).get("slot") == slot:
                self.supernova_verified_account = None
            self.clients.pop(slot, None)
        else:
            self.clients[slot] = client
            self.account_errors.pop(slot, None)

        if slot == 1:
            self.client = client
            self.readers = readers
            self.publisher.client = client
            self.ready = client is not None
        return readers

    def readers_for_slot(self, slot):
        return self.reader_groups.get(int(slot), [])

    def active_reader_entries(self):
        for slot in sorted(self.clients):
            client = self.clients.get(slot)
            if client is None:
                continue
            for reader in self.reader_groups.get(slot, []):
                yield slot, reader

    def account_configured(self, slot):
        if int(slot) == 1:
            return bool(self.settings.session or self.state.get("session_string", "") or 1 in self.clients)
        return bool(getattr(self.settings, "session_2", "") or self.state.get("session_string_2", "") or 2 in self.clients)

    def startup_status(self):
        return self.startup_error or "Подключение к аккаунту поставщика ещё выполняется"

    def options(self):
        return self.state.get("options", {})

    def enabled(self):
        return self.options().get("enabled", True)

    def set_option(self, key, value):
        options = self.options()
        options[key] = value
        self.state.set("options", options)
        self.wake.set()

    def request_reconnect(self):
        """Reload saved Telegram sessions without restarting the control bot."""
        self.reload_requested = True
        self.wake.set()

    async def connect_account(self, slot):
        slot = int(slot)
        client = self.clients.get(slot)
        if client is None:
            if slot == 1:
                raise LoginRequired("Сессия аккаунта 1 не подключена. Выполни /login 1")
            return False
        try:
            if not client.is_connected():
                await client.connect()
            if not await client.is_user_authorized():
                raise LoginRequired(f"Сессия аккаунта {slot} недействительна. Выполни /login {slot}")
            self.account_errors.pop(slot, None)
            return True
        except (errors.AuthKeyDuplicatedError, errors.UnauthorizedError) as exc:
            message = (
                f"Telegram отозвал сессию аккаунта {slot}. Останови другие копии и выполни /login {slot} заново"
            )
            if slot == 1:
                raise LoginRequired(message) from exc
            self.account_errors[slot] = message
            return False
        except LoginRequired:
            raise
        except Exception as exc:
            if slot == 1:
                raise
            self.account_errors[slot] = f"{type(exc).__name__}: {exc}"
            return False

    async def connect(self):
        if 1 not in self.clients:
            raise LoginRequired("Сессия аккаунта 1 не подключена. Выполни /login 1")
        if not await self.connect_account(1):
            raise LoginRequired("Сессия аккаунта 1 недействительна. Выполни /login 1")
        for slot in sorted(list(self.clients)):
            if slot == 1:
                continue
            ok = await self.connect_account(slot)
            if not ok:
                client = self.clients.get(slot)
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                self.attach_client(None, slot)

    def source_cache_key(self, source, slot=1):
        base = str(source.peer)
        return base if int(slot) == 1 else f"account{int(slot)}:{base}"

    def source_key(self, reader, slot=1):
        return self.source_cache_key(reader.source, slot)

    def source_index(self, source):
        for index, configured in enumerate(self.settings.sources):
            if configured == source:
                return index
        raise ValueError("Неизвестный источник")

    def source_items(self, source, items):
        # Source 1 is HI, including its account-2 price comparison. Apply the
        # restriction before merging so an outdated HI price cannot win for
        # Samsung or another non-Apple product. Other suppliers stay unrestricted.
        if self.channel_exclude_iphone.get(str(source.peer), False):
            def is_apple(item):
                block = physical_brand_label(item.block)
                title = FLAGS.sub("", item.title)
                return (block in {"Apple", "iPhone"} or bool(iphone_model(title)) or
                        bool(re.search(r"\b(?:apple|macbook|imac|ipad|airpods|airtag|homepod|mac\s+(?:mini|studio)|apple\s+watch)\b", title, re.I)))
            items = [item for item in items if not is_apple(item)]
        if not self.base_sources or source != self.base_sources[0]:
            return list(items)
        result = []
        for item in items:
            block = item.block
            if block in {"CPO", "ASIS"}:
                block = iphone_model(item.title) or product_block(item.title)
            if not item.accessory and physical_brand_label(block) in {"Apple", "iPhone"}:
                # Source provenance is derived from the cache entry or reader.
                result.append(replace(item, from_hi=True))
        return result

    def cached_items(self, include_closed=False):
        cache = self.state.get("sources", {})
        day = self.price_day()
        groups = []
        for slot in (1, 2):
            if slot == 2 and not self.account_configured(2):
                continue
            for source in self._slot_sources(slot):
                if not self.source_visible(source, slot):
                    continue
                value = cache.get(self.source_cache_key(source, slot), {})
                if value.get("status") in ("closed", "empty") and not include_closed:
                    continue
                if value.get("items") and (include_closed or value.get("price_day") == day):
                    groups.append(self.source_items(source, [Item.from_dict(item) for item in value["items"]]))
        groups.append(self.supernova_items())
        return merge_lowest(groups)

    def price_sources_snapshot(self, selected, request_keys, options, fresh_only=False):
        """Record evidence for the exact prices about to be published."""
        offers = []
        cache = self.state.get("sources", {})
        day = self.price_day()
        for slot in (1, 2):
            if slot == 2 and not self.account_configured(2):
                continue
            for source in self._slot_sources(slot):
                if not self.source_visible(source, slot):
                    continue
                value = cache.get(self.source_cache_key(source, slot), {})
                if (value.get("price_day") != day or value.get("status") != "open"
                        or (fresh_only and value.get("error"))):
                    continue
                for item in self.source_items(source, [Item.from_dict(row) for row in value.get("items", [])]):
                    offers.append((resolve_iphone_sim(item), f"{source.label} · аккаунт {slot}", value.get("last_success"), value.get("error")))
        snapshot = self.state.get("supernova_snapshot", {})
        for item in self.supernova_items():
            offers.append((resolve_iphone_sim(item), f"Supernova · аккаунт {snapshot.get('slot', '?')}", snapshot.get("file_time"), None))
        conflicts = conflicting_galaxy_book_keys([item for item, *_ in offers] + list(selected))
        index = {}
        enriched_offers = enrich_garmin_articles([item for item, *_ in offers] + list(selected))
        for item, (_, label, checked, error) in zip(enriched_offers, offers):
            index.setdefault((comparison_key(item, conflicts), item.price), []).append({
                "source": label, "title": item.title, "checked": checked, "error": error})
        rows = []
        for item in selected:
            requested = item.key in request_keys
            rows.append({"title": display_title(item), "purchase": price_text(item.price, item.currency),
                         "public": "По запросу" if requested else price_text(marked_price(item, self.settings, options), item.currency),
                         "sources": [] if requested else index.get((comparison_key(item, conflicts), item.price), [])})
        return rows

    async def render(self, closed=False, items=None, *, day=None):
        day = day or self.price_day()
        options = self.options()
        if options.get("availability_hidden", False):
            changes = await self.publisher.hide_existing()
            self.state.update({"last_publish": timestamp(), "published_items": 0, "publishing_price_day": None})
            return 0, changes
        original_order = options.get("physical_order")
        if "physical_order" not in options:
            # Adopt the already published layout once on upgrade. Empty orders
            # explicitly saved by the Reset button still mean default order.
            stored = self.state.get("published", {}) or {}
            binding = self.publisher.binding()
            target = self.state.get("publish_target", {}).get("chat_id")
            if target and hasattr(self.publisher, "configured_target"):
                # Bot API resolves the saved group only during publish().
                binding = f"botapi:{target}"
            if stored.get("binding") == binding:
                entries = sorted(stored.get("messages", {}).values(), key=lambda entry: int(entry["id"]))
                options["physical_order"] = physical_message_labels([
                    entry["content"] for entry in entries if entry.get("content")
                ])
        catalog = self.cached_items(include_closed=closed) if items is None else items
        # Some publication paths receive caller-provided items directly.
        # Apply the same variant-aware merge to every path before rendering.
        catalog = merge_lowest([catalog])
        request_only = []
        if not closed:
            expired = self.supernova_expired_items()
            conflicts = conflicting_galaxy_book_keys(list(catalog) + expired)
            available = {comparison_key(item, conflicts) for item in catalog}
            request_only = [item for item in merge_lowest([expired], conflicts)
                            if comparison_key(item, conflicts) not in available]
            catalog = list(catalog) + request_only
        if closed and not catalog:
            changes = await self.publisher.hide_existing()
            self.state.update({"last_publish": timestamp(), "published_items": 0, "publishing_price_day": None})
            return 0, changes
        selected = select_items(catalog, self.settings, options)
        if not closed:
            request_keys = {item.key for item in request_only}
            active = [item for item in selected if item.key not in request_keys]
            expired = [item for item in selected if item.key in request_keys]
            active_keys = {id(item) for item in select_samsung_regions(active)}
            expired_keys = {id(item) for item in select_samsung_regions(expired)}
            selected = [item for item in selected if id(item) in active_keys | expired_keys]
            selected = unique_public_offers(selected, request_keys, prefer_hi=options.get("hi_markup_rub") is not None)
        render_options = {**options, "_request_only_keys": {item.key for item in request_only}}
        pages = render_blocks(
            selected, self.settings, render_options, closed=closed,
            model_catalog=bool(getattr(self.publisher, "supports_model_catalog", False)),
        )
        if not closed:
            rendered_rows = sum(content.count("<code>") for content in pages.values())
            if rendered_rows != len(selected):
                raise RuntimeError(
                    f"Защита публикации: рендер потерял позиции ({rendered_rows} из {len(selected)}). "
                    "Текущий прайс оставлен без изменений."
                )
        # Remember every observed page, including pages added automatically.
        # Keep missing/disabled pages in the order so they return to their slots.
        if not closed:
            order = published_page_order(pages, options.get("physical_order", []))
            price_sources = self.price_sources_snapshot(selected, render_options["_request_only_keys"], options, fresh_only=items is not None)
            if day != self.price_day():
                await self.hide_previous_price_day()
                return 0, 0
            self.state.set("publishing_price_day", day)
        if not closed:
            log.info("Публикация прайса: %d позиций в %d постах", len(selected), len(pages))
        changes = await self.publisher.publish(pages)
        if not closed and day != self.price_day():
            changes += await self.publisher.hide_existing()
            self.state.update({"published_items": 0, "publishing_price_day": None,
                               "published_price_sources": {"time": timestamp(), "rows": []}})
            return 0, changes
        if not closed:
            latest_options = self.options()
            # Do not overwrite a manual reorder saved while publication ran.
            if latest_options.get("physical_order") == original_order and order != latest_options.get("physical_order"):
                latest_options["physical_order"] = order
                self.state.set("options", latest_options)
        update = {"last_publish": timestamp(), "published_revision": deployed_revision(),
                  "published_items": 0 if closed else len(selected), "publishing_price_day": None}
        update["published_price_sources"] = {"time": timestamp(), "day": day, "rows": [] if closed else price_sources}
        self.state.update(update)
        if not closed:
            categories = dict.fromkeys(entry.get("category", entry["brand"])
                                       for entry in getattr(pages, "models", {}).values())
            menus = len(self.state.get("model_menus", {}).get("messages", []))
            log.info("Прайс опубликован за %s: %d позиций, %d постов, разделов: %d, отдельных меню: %d, изменений: %d",
                     day, len(selected), len(pages), len(categories), menus, changes)
            if categories and changes:
                log.info("Разделы каталога: %s", ", ".join(categories))
            garmin = [item for item in selected if item.block == "Garmin"]
            if garmin:
                log.info("Артикулы Garmin: %d из %d", sum(bool(garmin_article(item.title)) for item in garmin), len(garmin))
        return len(selected), changes

    @staticmethod
    def _aggregate_status(values):
        values = list(values)
        if "open" in values:
            return "open"
        if values and all(value == "closed" for value in values):
            return "closed"
        if values and all(value in ("closed", "empty") for value in values):
            return "empty"
        return "error"

    def _both_fresh_open(self, source_statuses):
        return len(self.base_sources) >= 2 and all(status == "open" for status in source_statuses[:len(self.base_sources)])

    @staticmethod
    def _three_suppliers_closed(source_statuses):
        # Each entry is one configured supplier, already aggregated across its
        # accounts. An error or a missing response is not a closure.
        return sum(status == "closed" for status in source_statuses) >= 3

    async def sync(self, force=False):
        async with self.lock:
            self._auto_enable_availability()
            if not self.ready:
                return self.startup_status()
            if not self.enabled() and not force:
                return "Синхронизация остановлена"
            if asyncio.get_running_loop().time() < self.retry_after:
                return "Ожидаю завершения FloodWait от Telegram"
            self.busy = True
            self.sync_started_at = time.monotonic()
            self.last_attempt = asyncio.get_running_loop().time()
            self.sync_phase = "Подключаюсь к Telegram"
            try:
                await self.connect()
                await self.hide_previous_price_day()
                self.state.set("last_check", timestamp())

                old_cache = self.state.get("sources", {})
                cache = dict(old_cache)
                errors_found = []
                fresh_by_source = {index: [] for index in range(len(self.settings.sources))}
                fresh_open_groups = []
                timed_out_visible = []
                entries = list(self.active_reader_entries())

                for position, (slot, reader) in enumerate(entries, 1):
                    index = self.source_index(reader.source)
                    key = self.source_key(reader, slot)
                    label = reader.source.label + (f" · аккаунт {slot}" if slot > 1 else "")
                    self.sync_phase = f"Читаю {label} ({position}/{len(entries)})"
                    log.info("Чтение прайса источника %d/%d, аккаунт %d", position, len(entries), slot)
                    try:
                        budget = min(MAX_SOURCE_SECONDS, self.settings.response_timeout * (len(reader.source.buttons) + self.settings.catalog_pages + 1) * 2 + 120)
                        result = await asyncio.wait_for(reader.fetch(), timeout=budget)
                        observed = timestamp()
                        day = result.day or self.price_day(observed)
                        previous = cache.get(key, {})
                        status = "closed" if result.closed else ("open" if result.items else "empty")
                        eligible = self.source_items(reader.source, result.items)
                        retained = self.source_items(reader.source, [
                            Item.from_dict(item) for item in previous.get("items", [])
                        ]) if result.closed else eligible
                        record_prices(self.state, day, key, label, result.items, observed)
                        fresh_by_source[index].append((day, status))
                        cache[key] = {
                            "status": status,
                            "checked": observed,
                            "last_success": observed,
                            "status_day": day,
                            "price_day": previous.get("price_day") if result.closed else day,
                            "messages_count": (getattr(reader, "last_read_stats", None) or {}).get("messages"),
                            "parsed_count": len(result.items),
                            "price_rows_count": (getattr(reader, "last_read_stats", None) or {}).get("price_rows"),
                            "text_posts_count": (getattr(reader, "last_read_stats", None) or {}).get("text_posts"),
                            "ignored_caption_posts_count": (getattr(reader, "last_read_stats", None) or {}).get("ignored_caption_posts"),
                            "read_caption_posts_count": (getattr(reader, "last_read_stats", None) or {}).get("read_caption_posts"),
                            "ignored_photo_posts_count": (getattr(reader, "last_read_stats", None) or {}).get("ignored_photo_posts"),
                            "ignored_video_posts_count": (getattr(reader, "last_read_stats", None) or {}).get("ignored_video_posts"),
                            "ignored_media_count": (getattr(reader, "last_read_stats", None) or {}).get("ignored_media"),
                            "price_files_count": (getattr(reader, "last_read_stats", None) or {}).get("price_files"),
                            "items": [item.to_dict() for item in retained],
                            "rejected": result.rejected[:200],
                            "rejected_count": len(result.rejected),
                            "error": None,
                            "account": slot,
                        }
                        if status == "open" and self.source_visible(reader.source, slot):
                            fresh_open_groups.append((day, eligible))
                    except (errors.AuthKeyDuplicatedError, errors.UnauthorizedError) as exc:
                        if slot == 1:
                            raise LoginRequired("Сессия Telegram отозвана; выполни /login 1 заново") from exc
                        error = f"Сессия аккаунта {slot} отозвана: {exc}"
                        self.account_errors[slot] = error
                        old = cache.get(key, {})
                        cache[key] = {**old, "error": error, "checked": timestamp(), "account": slot}
                        fresh_by_source[index].append((self.price_day(), "error"))
                        errors_found.append(label + ": " + error)
                    except errors.FloodWaitError as exc:
                        if slot == 1:
                            raise
                        error = f"FloodWait {exc.seconds} сек."
                        old = cache.get(key, {})
                        cache[key] = {**old, "error": error, "checked": timestamp(), "account": slot}
                        fresh_by_source[index].append((self.price_day(), "error"))
                        errors_found.append(label + ": " + error)
                    except Exception as exc:
                        if isinstance(exc, asyncio.TimeoutError) and self.source_visible(reader.source, slot):
                            timed_out_visible.append(label)
                        log.warning("Не удалось прочитать %s: %s", label, type(exc).__name__)
                        old = cache.get(key, {})
                        stats = getattr(reader, "last_read_stats", None) or {}
                        cache[key] = {
                            **old,
                            "error": f"{type(exc).__name__}: {exc}",
                            "checked": timestamp(),
                            "messages_count": stats.get("messages"),
                            "parsed_count": stats.get("parsed"),
                            "price_rows_count": stats.get("price_rows"),
                            "text_posts_count": stats.get("text_posts"),
                            "ignored_caption_posts_count": stats.get("ignored_caption_posts"),
                            "read_caption_posts_count": stats.get("read_caption_posts"),
                            "ignored_photo_posts_count": stats.get("ignored_photo_posts"),
                            "ignored_video_posts_count": stats.get("ignored_video_posts"),
                            "ignored_media_count": stats.get("ignored_media"),
                            "price_files_count": stats.get("price_files"),
                            "account": slot,
                        }
                        fresh_by_source[index].append((self.price_day(), "error"))
                        errors_found.append(label + ": " + str(exc))

                self.state.set("sources", cache)
                await self.hide_previous_price_day()
                day = self.price_day()
                fresh_open_groups = [group for observed_day, group in fresh_open_groups if observed_day == day]
                statuses = [
                    self._aggregate_status(status for observed_day, status in statuses if observed_day == day)
                    for statuses in fresh_by_source.values()
                ]
                log.info("Чтение прайса завершено за %s: %d открытых источников, %d ошибок",
                         day, len(fresh_open_groups), len(errors_found))
                if self._three_suppliers_closed(statuses):
                    await self.render(closed=True)
                    message = "Три поставщика закрыты: цены скрыты"
                    self.state.set("last_result", message)
                    return message
                if timed_out_visible:
                    message = "Не удалось вовремя прочитать: " + ", ".join(timed_out_visible) + ". Последний опубликованный прайс сохранён."
                    self.state.set("last_result", message)
                    return message
                fresh_supernova = self.supernova_items()
                if (self.settings.sources and statuses and all(status in ("closed", "empty") for status in statuses)
                        and not fresh_supernova):
                    await self.render(closed=True)
                    message = "Все поставщики закрыты или прайсы удалены: цены скрыты"
                    self.state.set("last_result", message)
                    return message

                if not fresh_open_groups and (not fresh_supernova or errors_found):
                    message = "Прайс сохранён; нет свежего открытого источника"
                    if errors_found:
                        message += ": " + " | ".join(errors_found)
                    self.state.set("last_result", message)
                    return message

                if not is_open(self.settings) and not self._both_fresh_open(statuses):
                    await self.publisher.hide_existing()
                    message = (
                        f"До {self.settings.open_hour:02d}:00: ждём открытия обоих поставщиков. "
                        "Цены скрыты"
                    )
                    self.state.set("last_result", message)
                    return message

                # Every fresh account/source result participates. Identical variants
                # choose the lowest purchase price before markup.
                catalog = merge_lowest(fresh_open_groups + [fresh_supernova])
                self.sync_phase = "Публикую прайс"
                count, changes = await self.render(items=catalog, day=day)
                source_note = "/".join(statuses)
                if fresh_supernova:
                    source_note += ("/" if source_note else "") + "Supernova: открыт"
                account_note = " + аккаунт 2" if 2 in self.clients else ""
                message = (
                    ("Наличие скрыто вручную; " if self.options().get("availability_hidden", False)
                     else f"Прайс обновлён: {count} позиций, изменений: {changes}; ") +
                    f"источники: {source_note}{account_note}"
                )
                self.state.set("last_result", message)
                return message

            except errors.FloodWaitError as exc:
                self.retry_after = asyncio.get_running_loop().time() + exc.seconds + 1
                message = f"Telegram просит подождать {exc.seconds} сек."
                self.state.set("last_result", message)
                return message
            except LoginRequired:
                raise
            except Exception as exc:
                message = f"Ошибка: {type(exc).__name__}: {exc}"
                self.state.set("last_result", message)
                log.exception("Ошибка синхронизации")
                return message
            finally:
                self.busy = False
                self.sync_phase = ""
                self.last_finished = asyncio.get_running_loop().time()

    async def pause(self):
        async with self.lock:
            self.set_option("enabled", False)

    async def set_availability_hidden(self, hidden, now=None):
        async with self.lock:
            options = self.options()
            options["availability_hidden"] = bool(hidden)
            if hidden:
                local_now = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(self.settings.timezone))
                opening = local_now.replace(hour=self.settings.open_hour, minute=0, second=0, microsecond=0)
                if opening <= local_now:
                    opening += timedelta(days=1)
                options["availability_reopen_at"] = opening.astimezone(timezone.utc).isoformat()
            else:
                options.pop("availability_reopen_at", None)
            self.state.set("options", options)
            self.wake.set()
            if hidden:
                return await self.render(closed=True)
            # Fetch before showing prices: cached offers may be stale or the
            # suppliers may still be closed. The controller starts sync.
            self.last_attempt = 0
            return 0, 0

    def _auto_enable_availability(self, now=None):
        options = self.options()
        if not options.get("availability_hidden") or not options.get("availability_reopen_at"):
            return False
        try:
            opening = datetime.fromisoformat(options["availability_reopen_at"])
            if opening.tzinfo is None:
                return False
        except (ValueError, TypeError):
            return False
        if (now or datetime.now(timezone.utc)) < opening:
            return False
        options["availability_hidden"] = False
        options.pop("availability_reopen_at", None)
        self.state.set("options", options)
        self.last_attempt = 0
        return True

    def _cached_source_statuses(self, cache):
        result = []
        day = self.price_day()
        for source in self.settings.sources:
            values = []
            for slot in (1, 2):
                if slot == 2 and not self.account_configured(2):
                    continue
                if source not in self._slot_sources(slot):
                    continue
                value = cache.get(self.source_cache_key(source, slot), {})
                if value.get("error"):
                    values.append("error")
                elif value.get("status") and (value.get("status_day") or self.price_day(value.get("last_success") or "")) == day:
                    values.append(value.get("status"))
            result.append(self._aggregate_status(values))
        return result

    async def refresh_format(self):
        async with self.lock:
            if not self.ready:
                raise RuntimeError(self.startup_status())
            await self.connect()
            await self.hide_previous_price_day()
            cache = self.state.get("sources", {})
            statuses = self._cached_source_statuses(cache)
            closed = (self._three_suppliers_closed(statuses) or
                      (bool(statuses) and all(status in ("closed", "empty") for status in statuses) and not self.supernova_items()))
            if closed:
                return await self.render(closed=True)
            return await self.render(closed=False)

    def status(self):
        options = self.options()
        cache = self.state.get("sources", {})
        account_1 = "подключён" if 1 in self.clients and self.ready else "не подключён"
        if 2 in self.clients:
            account_2 = "подключён"
        elif self.account_configured(2):
            account_2 = "ошибка: " + self.account_errors.get(2, "ожидает подключения")
        else:
            account_2 = "не подключён"
        lines = [
            "🟢 Синхронизация: включена" if self.enabled() else "⏸ Синхронизация: остановлена",
            "📦 Наличие: скрыто вручную" if options.get("availability_hidden", False) else "📦 Наличие: показ включён",
            f"Telegram: аккаунт 1 — {account_1}; аккаунт 2 — {account_2}",
            f"Интервал: {options.get('poll_seconds', self.settings.poll_seconds) // 60} мин.",
            f"Базовая наценка (₽): {options.get('markup_base_rub', options.get('markup', str(self.settings.markup)))} + {options.get('markup_percent', str(self.settings.markup_percent))}%",
            "SIM: " + options.get("sim_filter", self.settings.sim_filter),
            "Последняя проверка: " + self.state.get("last_check", "ещё не было"),
            "Результат: " + self.state.get("last_result", "ожидание"),
        ]
        if self.busy:
            lines.append("Сейчас: " + self.sync_progress())
        if not self.ready:
            lines[0] = "⚠️ Чтение прайса недоступно: " + self.startup_status()
        for slot in (1, 2):
            if slot == 2 and not self.account_configured(2):
                continue
            for source in self._slot_sources(slot):
                value = cache.get(self.source_cache_key(source, slot), {})
                status = "ошибка чтения" if value.get("error") else {
                    "open": "открыт", "closed": "закрыт"
                }.get(value.get("status"), "неизвестно")
                suffix = f" · аккаунт {slot}" if slot > 1 else ""
                lines.append(
                    f"{source.label}{suffix}: {status}; получено позиций: {len(value.get('items', []))}; "
                    f"не распознано строк: {value.get('rejected_count', 0)}"
                )
        lines.append(f"Опубликовано позиций: {self.state.get('published_items', 0)}")
        if revision := deployed_revision():
            lines.append(f"Версия бота: {revision}")
        if published_revision := self.state.get("published_revision"):
            lines.append(f"Версия последней публикации: {published_revision}")
        return "\n".join(lines)

    async def disconnect_clients(self):
        for slot, client in list(self.clients.items()):
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass
            self.attach_client(None, slot)
        self.ready = False

    async def run(self):
        last_start_state = is_open(self.settings)
        last_day = self.price_day()
        log.info("Обновление прайса: %s, ручное скрытие: %s",
                 "включено" if self.enabled() else "на паузе",
                 "да" if self.options().get("availability_hidden", False) else "нет")
        while not self.stop_event.is_set() and not self.reload_requested:
            self.wake.clear()
            self._auto_enable_availability()
            now = asyncio.get_running_loop().time()
            start_state = is_open(self.settings)
            day = self.price_day()
            interval = self.options().get("poll_seconds", self.settings.poll_seconds)
            due = (sync_due(now, self.last_attempt, self.last_finished, interval)
                   or start_state != last_start_state or day != last_day)
            if self.enabled() and due and not self.busy and now >= self.retry_after:
                try:
                    await self.sync()
                except LoginRequired as exc:
                    self.startup_error = str(exc)
                    return
                last_start_state = start_state
                last_day = day
            if self.reload_requested:
                return
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass

    async def run_supernova(self):
        """Poll separately so a slow supplier does not block receiving the XLSX."""
        try:
            while not self.stop_event.is_set() and not self.reload_requested:
                self.supernova_wake.clear()
                await self.poll_supernova()
                config = self.state.get("supernova_settings", {})
                if config.get("enabled") and self.state.get("supernova_auto") is None:
                    self.state.set("supernova_auto", {"enabled": True, "slot": config.get("slot"), "next_attempt": 0})
                if self.state.get("supernova_auto", {}).get("enabled") and self.ready and self.enabled():
                    try:
                        self.start_supernova_export()
                    except ValueError:
                        pass
                try:
                    await asyncio.wait_for(self.supernova_wake.wait(), timeout=30)
                except asyncio.TimeoutError:
                    pass
        finally:
            await self.cancel_supernova_export()
            if self.supernova_refresh_task and not self.supernova_refresh_task.done():
                self.supernova_refresh_task.cancel()
                await asyncio.gather(self.supernova_refresh_task, return_exceptions=True)
