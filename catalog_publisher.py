"""Ordered price posts and a persistent two-column navigation message."""
import asyncio
import html
import json
import re
from collections import Counter

from bot_publisher import digest, is_missing_message_error
from first_message_publisher import PinnedBotAPIPublisher
from prices import CATALOG_CATEGORIES, iphone_bundle_key, physical_message_labels, physical_page_labels, physical_order_label


CATALOG_TEXT = "🗂 КАТАЛОГ\nВыбери раздел. Чтобы заказать, пришли строку с ценой менеджеру."
MODEL_MENUS = "model_menus"
MENU_PAGE_SIZE = 80
SECTION_PAGE_SIZE = 12


def message_link(chat_id, message_id, username=""):
    if username:
        return f"https://t.me/{username.lstrip('@')}/{message_id}"
    marked = str(chat_id)
    if marked.startswith("-100"):
        return f"https://t.me/c/{marked[4:]}/{message_id}"
    return None


def back_button(chat_id, message_id, text):
    return {"inline_keyboard": [[{"text": text, "url": message_link(chat_id, message_id)}]]}


def post_link_label(brand, labels):
    names = [re.sub(r"^" + re.escape(brand) + r"\s+", "", label, flags=re.I) for label in labels]
    label = " / ".join(names)
    if len(label) <= 48:
        return label
    lead = names[0]
    if len(lead) > 31:
        lead = lead[:30].rstrip() + "…"
    return lead if len(names) == 1 else f"{lead} и ещё {len(names) - 1}"


def page_title(content):
    match = re.match(r"<b>\s*(?:—\s*)?(.*?)(?:\s*—)?\s*</b>", content)
    return html.unescape(match[1]) if match else "Прайс"


def iphone_catalog_group(title):
    """One catalog button per physical iPhone generation message."""
    name = re.sub(r"\s+", " ", title).casefold().strip()
    if not name.startswith("iphone"):
        return ""
    numbers = [int(value) for value in re.findall(r"\b(\d{1,2})\b", name)]
    if numbers and all(11 <= value <= 15 for value in numbers):
        return "iPhone 11–15"
    if numbers:
        return f"iPhone {numbers[0]}"
    if "air" in name:
        return "iPhone 17"
    return "iPhone"


def apple_catalog_label(content):
    """Human-readable label for split Apple physical posts."""
    if page_title(content).casefold().strip() != "apple":
        return ""

    sections = [
        re.sub(r"\s+", " ", html.unescape(value)).strip()
        for value in re.findall(r"<b>—\s*(.*?)\s*—</b>", content, re.I)
    ]
    names = []
    for section in sections:
        value = section.casefold()
        if value.startswith("airpods"):
            label = "AirPods"
        elif value.startswith("apple watch"):
            label = "Apple Watch"
        elif value.startswith("ipad"):
            label = "iPad"
        elif value.startswith(("macbook", "mac mini", "mac studio", "imac")):
            label = "MacBook" if value.startswith(("macbook", "imac")) else section
        else:
            label = section
        if label not in names:
            names.append(label)
    return " / ".join(names)


def catalog_labels(content):
    """Base label of one physical Telegram post."""
    title = re.sub(r"\s+", " ", page_title(content)).strip() or "Прайс"
    label = physical_order_label(title)
    if len(label) > 64:
        label = label[:61].rstrip() + "…"
    return [label]


def iphone_model_label(raw):
    raw = re.sub(r"\s+", " ", raw).strip()
    if raw.casefold() == "iphone air":
        return "iPhone Air"
    match = re.fullmatch(r"iPhone\s+(\d{1,2}e?)(?:\s+(Plus|Pro(?:\s+Max)?))?", raw, re.I)
    if not match:
        return ""
    result = "iPhone " + match.group(1)
    suffix = match.group(2)
    if suffix:
        suffix = re.sub(r"\s+", " ", suffix).title().replace("Pro Max", "Pro Max")
        result += " " + suffix
    return result


def catalog_group(title):
    """Map physical post headings to a small public navigation set."""
    name = title.casefold().strip()
    if name.startswith("iphone"):
        return iphone_catalog_group(title)
    if name.startswith(("apple watch", "airpods", "ipad", "macbook", "mac mini", "mac studio", "apple tv", "apple", "cpo", "asis")):
        return "Apple"
    if name.startswith("samsung"):
        return "Samsung"
    if name.startswith(("honor", "realme", "huawei", "tecno", "xiaomi", "google", "oneplus", "oppo", "vivo", "nothing", "nubia", "infinix")):
        return "Смартфоны"
    if name.startswith(("oura", "coros", "garmin", "ray-ban")):
        return "Часы / носимое"
    if name.startswith(("bowers", "harman", "bose", "marshall", "jbl", "anker", "rode")):
        return "Аудио"
    if name.startswith(("dji", "insta360", "gopro", "kodak", "fujifilm", "canon", "sony")):
        return "Фото / видео"
    if name.startswith(("nintendo", "playstation", "xbox")):
        return "Игры"
    return "Другое"


class CatalogPublisher(PinnedBotAPIPublisher):
    supports_model_catalog = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.layout_lock = asyncio.Lock()
        self._price_markups = {}

    def price_reply_markup(self, key):
        return self._price_markups.get(key)

    def arrange_manifest(self, pages, manifest):
        """Assign ordered pages to existing Telegram slots in chronological order."""
        slots = sorted((entry for entry in manifest.values() if entry.get("id")),
                       key=lambda entry: int(entry["id"]))
        arranged = {}
        for key, entry in zip(pages, slots):
            arranged[key] = entry
        # Retain surplus IDs until publish() successfully deletes them.
        for entry in slots[len(pages):]:
            key = f"__surplus_slot__:{entry['id']}"
            while key in pages or key in arranged:
                key += ":old"
            arranged[key] = entry
        return arranged

    def catalog_records(self, state_key="catalog"):
        stored = self.state.get(state_key, {}) or {}
        return stored.get("messages", []) if stored.get("binding") == self.binding() else []

    def save_catalog(self, records, state_key="catalog"):
        self.state.set(state_key, {"binding": self.binding(), "messages": records})

    async def _trim_catalog(self, records, count=0, state_key="catalog"):
        while len(records) > count:
            try:
                await self._delete(records[-1]["id"])
            except RuntimeError as exc:
                if not is_missing_message_error(exc):
                    raise
            records.pop()
            self.save_catalog(records, state_key)

    async def _before_recreate_first(self):
        """Remove navigation first, then prices, before recreating the intro.

        That guarantees the physical Telegram order remains:
        first message -> price blocks -> catalog.
        """
        records = self.catalog_records()
        for record in list(records):
            if not record.get("id"):
                continue
            try:
                await self._delete(record["id"])
            except RuntimeError as exc:
                if not is_missing_message_error(exc):
                    raise
        if records:
            self.save_catalog([])
        for state_key in (MODEL_MENUS, "samsung_menu"):
            await self._trim_catalog(self.catalog_records(state_key), state_key=state_key)
        return await super()._before_recreate_first()

    async def _catalog_entry(self, records, index, text, keyboard, state_key="catalog"):
        record = records[index] if index < len(records) else {}
        payload = {"chat_id": self.target, "text": text,
                   "reply_markup": {"inline_keyboard": keyboard}, "disable_web_page_preview": True}
        content_hash = digest(json.dumps([text, keyboard], ensure_ascii=False, sort_keys=True))
        changed = 0
        needs_edit = record.get("hash") != content_hash
        if record.get("id") and needs_edit:
            try:
                await self.api("editMessageText", message_id=record["id"], **payload)
                changed = int(needs_edit)
            except RuntimeError as exc:
                error = str(exc).lower()
                if is_missing_message_error(exc):
                    record = {}
                elif "message is not modified" not in error:
                    raise
        if not record.get("id"):
            message = await self.api("sendMessage", disable_notification=True, **payload)
            record = {"id": int(message["message_id"])}
            changed = 1
        previous = records[index] if index < len(records) else {}
        record = {**record, "hash": content_hash, "text": text}
        if state_key == MODEL_MENUS:
            record["keyboard"] = keyboard
        if index == len(records):
            records.append(record)
        else:
            records[index] = record
        if previous != record:
            self.save_catalog(records, state_key)
        if changed:
            await asyncio.sleep(max(0, self.settings.send_delay))
        return changed

    def _model_batches(self, pages):
        if not message_link(self.target, 1):
            return [], {}, []
        models = getattr(pages, "models", {})
        if not models:
            published = self.state.get("published_navigation", {})
            if published.get("binding") == self.binding():
                models = {entry["page_key"]: entry for entry in published.get("entries", []) if entry.get("brand")}
        groups = {}
        for key in pages:
            if key in models:
                model = models[key]
                category = model.get("category", model["brand"])
                groups.setdefault(category, []).append(key)
        batches = []
        direct = []
        for category, keys in groups.items():
            if len(keys) == 1:
                direct.append(keys[0])
                continue
            brand_counts = Counter(models[key]["brand"] for key in keys)
            links = []
            for key in keys:
                model = models[key]
                brand = model["brand"]
                labels = model.get("model_labels") or [model["label"]]
                if brand == category:
                    label = post_link_label(brand, labels)
                elif brand_counts[brand] == 1:
                    label = brand
                else:
                    label = f"{brand} · {post_link_label(brand, labels)}"
                links.append((key, label))
            chunks = [links[i:i + SECTION_PAGE_SIZE] for i in range(0, len(links), SECTION_PAGE_SIZE)]
            batches.extend((category, index, len(chunks), chunk) for index, chunk in enumerate(chunks))
        return batches, models, direct

    async def _prepare_model_menus(self, count):
        binding = self.binding()
        existing = self.catalog_records(MODEL_MENUS)
        if existing and count:
            index = int(self.state.get("publication_probe_cursor", 0)) % len(existing)
            record = existing[index]
            if record.get("hash"):
                try:
                    await self.api("editMessageText", chat_id=self.target, message_id=record["id"],
                                   text=record["text"], reply_markup={"inline_keyboard": record["keyboard"]},
                                   disable_web_page_preview=True)
                except RuntimeError as exc:
                    if is_missing_message_error(exc):
                        existing.pop(index)
                    elif "message is not modified" not in str(exc).lower():
                        raise

        # Menus occupy the earliest managed slots. The remaining price slots are
        # sorted by message ID by the publisher, so menus cannot split a brand.
        previous = self.state.get("published", {})
        manifest = previous.get("messages", {}) if previous.get("binding") == binding else {}
        menus = {int(record["id"]): record for record in existing}
        prices = {int(entry["id"]): key for key, entry in manifest.items() if entry.get("id")}
        chosen = set(sorted(menus.keys() | prices.keys())[:count])
        records = [menus.get(ident, {"id": ident}) for ident in sorted(chosen)]
        price_slots = {key: entry for key, entry in manifest.items()
                       if entry.get("id") and int(entry["id"]) not in chosen}
        for ident, record in menus.items():
            if ident not in chosen:
                price_slots[f"__menu_slot__:{ident}"] = {
                    "id": ident, "reply_markup": {"inline_keyboard": record.get("keyboard", [])},
                }
        if records != self.catalog_records(MODEL_MENUS) or price_slots != manifest:
            self.state.update({
                "published": {"binding": binding, "messages": price_slots},
                MODEL_MENUS: {"binding": binding, "messages": records},
            })

        changes = 0
        while len(records) < count:
            changes += await self._catalog_entry(records, len(records), "Раздел прайса", [], MODEL_MENUS)
        return records, changes

    async def _update_model_menus(self, batches, records, catalog_id):
        manifest = self.state.get("published", {}).get("messages", {})
        changes = 0
        for position, (category, index, count, keys) in enumerate(batches):
            buttons = [
                {"text": label,
                 "url": message_link(self.target, manifest[key]["id"])}
                for key, label in keys
            ]
            rows = [[button] for button in buttons]
            text = category
            if count > 1:
                text += f"\nСтраница {index + 1} из {count}"
                links = []
                if index > 0:
                    links.append({"text": "‹ Назад", "url": message_link(self.target, records[position - 1]["id"])})
                if index + 1 < count:
                    links.append({"text": "Дальше ›", "url": message_link(self.target, records[position + 1]["id"])})
                rows.append(links)
            rows.append([{"text": "‹ К каталогу", "url": message_link(self.target, catalog_id)}])
            changes += await self._catalog_entry(records, position, text, rows, MODEL_MENUS)
        return changes

    def _price_return_buttons(self, batches, menu_records, direct, catalog_id=None):
        buttons = {
            key: back_button(self.target, menu_records[i]["id"], "‹ К разделу")
            for i, (_, _, _, keys) in enumerate(batches) for key, _ in keys
        }
        if catalog_id:
            buttons.update(dict.fromkeys(direct, back_button(self.target, catalog_id, "‹ К каталогу")))
        return buttons

    async def _update_price_returns(self, buttons):
        stored = self.state.get("published", {})
        manifest = stored.get("messages", {})
        changes = 0
        for key, markup in buttons.items():
            entry = manifest[key]
            if entry.get("reply_markup") == markup:
                continue
            try:
                await self.api("editMessageReplyMarkup", chat_id=self.target, message_id=entry["id"],
                               reply_markup=markup)
                changes += 1
            except RuntimeError as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
            entry["reply_markup"] = markup
            self.state.set("published", stored)
            await asyncio.sleep(max(0, self.settings.send_delay))
        return changes

    async def _prepare_catalog(self, count):
        """Keep navigation after all current price posts."""
        records = self.catalog_records()
        stored = self.state.get("published", {}) or {}
        manifest = stored.get("messages", {}) if stored.get("binding") == self.binding() else {}
        price_ids = [int(entry["id"]) for entry in manifest.values() if entry.get("id")]
        catalog_ids = [int(record["id"]) for record in records if record.get("id")]
        # Telegram cannot move a message. Recreate the catalog only when a new
        # price post appears after it, or its old record needs repair.
        must_rebuild = bool(records) and (
            any(record.get("pinned") for record in records)
            or any(int(record["id"]) in price_ids for record in records if record.get("id"))
            or bool(price_ids and catalog_ids and min(catalog_ids) <= max(price_ids))
        )
        if must_rebuild:
            for record in list(records):
                try:
                    await self._delete(record["id"])
                except RuntimeError as exc:
                    if not is_missing_message_error(exc):
                        raise
            records = []
            self.save_catalog(records)

        for index in range(count):
            if index >= len(records) or not records[index].get("hash"):
                await self._catalog_entry(records, index, CATALOG_TEXT + "\n\nОбновляю разделы…", [])
        return records

    async def _update_catalog(self, pages, records, models, model_menus):
        manifest = self.state.get("published", {}).get("messages", {})
        buttons = []
        navigation = []
        contents = list(pages.values())
        labels = physical_page_labels(pages)

        apple_total = sum(
            1 for content in contents
            if page_title(content).casefold().strip() == "apple"
        )
        apple_labels = [apple_catalog_label(content) for content in contents
                        if page_title(content).casefold().strip() == "apple"]
        label_counts = {}
        categories_added = set()

        for (key, content), title in zip(pages.items(), labels):
            if key not in manifest:
                continue
            link = message_link(self.target, manifest[key]["id"])
            if not link:
                continue

            is_apple = page_title(content).casefold().strip() == "apple"
            if is_apple and apple_total >= 2:
                label = apple_catalog_label(content) or title
                occurrence = re.fullmatch(r"Apple\s+·\s+(\d+)", title)
                if occurrence and label != title and apple_labels.count(label) > 1:
                    label += " · " + occurrence.group(1)
            else:
                label = title
            count = label_counts.get(label, 0) + 1
            label_counts[label] = count
            if count > 1:
                label = f"{label} · {count}"

            if len(label) > 64:
                label = label[:61].rstrip() + "…"
            entry = {"order_key": title, "label": label, "page_key": key,
                     "message_id": int(manifest[key]["id"])}
            model = models.get(key)
            if model:
                category = model.get("category", model["brand"])
                entry.update(model, label=model["label"])
                if category not in categories_added:
                    destination = model_menus.get(category, manifest[key]["id"])
                    buttons.append({"text": category, "url": message_link(self.target, destination)})
                    categories_added.add(category)
            else:
                buttons.append({"text": label, "url": link})
            navigation.append(entry)

        if any(model.get("category") for model in models.values()):
            ranks = {category: index for index, category in enumerate(CATALOG_CATEGORIES)}
            buttons.sort(key=lambda button: ranks.get(button["text"], len(ranks)))
        batches = [buttons[start:start + MENU_PAGE_SIZE] for start in range(0, len(buttons), MENU_PAGE_SIZE)] or [[]]
        changes = 0

        # Create any extra catalog pages before adding inter-page links so every
        # referenced message id already exists.
        while len(records) < len(batches):
            changes += await self._catalog_entry(
                records, len(records), CATALOG_TEXT + "\n\nОбновляю разделы…", []
            )

        for index, batch in enumerate(batches):
            rows = [batch[start:start + 2] for start in range(0, len(batch), 2)]
            text = CATALOG_TEXT + (f"\nСтраница {index + 1} из {len(batches)}" if len(batches) > 1 else "")
            if not pages:
                text += "\n\nПока нет выбранных позиций."
            elif not batch:
                text += "\n\nСсылки на посты доступны в каналах и супергруппах."
            if index + 1 < len(batches):
                link = message_link(self.target, records[index + 1]["id"])
                if link:
                    rows.append([{"text": "Следующие разделы →", "url": link}])
            changes += await self._catalog_entry(records, index, text, rows)
        await self._trim_catalog(records, len(batches))
        # The order editor must use the exact successfully published buttons,
        # not a separate render of a potentially different cached stock set.
        self.state.set("published_navigation", {"binding": self.binding(), "entries": navigation})
        return changes

    async def _repair_first_message_layout_once(self):
        text = str(self.state.get("first_message_text", "") or "").strip()
        if not text or self.state.get("first_message_layout_version", 0) >= 2:
            return

        records = self.catalog_records()
        first = self.state.get("first_message", {}) or {}
        ids = []
        if first.get("id"):
            ids.append(int(first["id"]))
        ids.extend(int(record["id"]) for record in records if record.get("id"))
        for message_id in dict.fromkeys(ids):
            try:
                await self._delete(message_id)
            except RuntimeError as exc:
                if not is_missing_message_error(exc):
                    raise
        self.save_catalog([])
        for state_key in (MODEL_MENUS, "samsung_menu"):
            await self._trim_catalog(self.catalog_records(state_key), state_key=state_key)
        self.state.set("first_message", {})
        await self._clear_managed_price_posts()
        self.state.set("first_message_layout_version", 2)

    async def publish(self, pages):
        async with self.layout_lock:
            await self.ensure_target()
            await self._repair_first_message_layout_once()
            await self._ensure_first_message()
            batches, models, direct = self._model_batches(pages)
            menu_records, changes = await self._prepare_model_menus(len(batches))
            root = self.catalog_records()
            self._price_markups = self._price_return_buttons(
                batches, menu_records, direct, root[0]["id"] if root else None,
            )
            try:
                changes += await super().publish(pages)
                manifest = self.state.get("published", {}).get("messages", {})
                price_ids = [manifest[key]["id"] for key in pages]
                if models and price_ids != sorted(price_ids):
                    # A post deleted after the recovery probe may have been
                    # replaced at the end. Restore physical order before linking.
                    changes += await super().publish(pages)
            finally:
                self._price_markups = {}
            records = await self._prepare_catalog(1)
            root_id = records[0]["id"]
            changes += await self._update_model_menus(batches, menu_records, root_id)
            menu_ids = {brand: menu_records[i]["id"] for i, (brand, first, _, _) in enumerate(batches) if not first}
            force_catalog = int(self.state.get("catalog_layout_version", 0) or 0) < 10
            if force_catalog:
                for record in records:
                    record["hash"] = ""
                self.save_catalog(records)
            changes += await self._update_catalog(pages, records, models, menu_ids)
            if records[0]["id"] != root_id:
                root_id = records[0]["id"]
                changes += await self._update_model_menus(batches, menu_records, root_id)
            changes += await self._update_price_returns(
                self._price_return_buttons(batches, menu_records, direct, root_id)
            )
            if force_catalog:
                self.state.set("catalog_layout_version", 10)
            await self._trim_catalog(self.catalog_records("samsung_menu"), state_key="samsung_menu")
            return changes

    async def set_first_message(self, text):
        async with self.layout_lock:
            await self.ensure_target()
            previous = self.state.get("first_message", {}) or {}
            if not previous.get("id") or previous.get("binding") != self.binding():
                # Establish a newly requested intro ahead of the rebuilt catalog.
                records = self.catalog_records()
                for record in list(records):
                    try:
                        await self._delete(record["id"])
                    except RuntimeError as exc:
                        if "message to delete not found" not in str(exc).lower():
                            raise
                    records.remove(record)
                    self.save_catalog(records)
            changes = await super().set_first_message(text)
            self.state.set("first_message_layout_version", 2)
            return changes
