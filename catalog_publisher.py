"""Ordered price posts and a persistent two-column navigation message."""
import asyncio
import html
import json
import re

from bot_publisher import digest, is_missing_message_error
from first_message_publisher import PinnedBotAPIPublisher
from prices import iphone_bundle_key, physical_message_labels, physical_page_labels, physical_order_label


CATALOG_TEXT = "🗂 КАТАЛОГ — выбери модель или категорию\nНажми на кнопку — перейдёшь к нужной части прайса.\nСкопируй позицию вместе с ценой и пришли её менеджеру."
SAMSUNG_MENU_TEXT = "Samsung\nВыбери модель"
MENU_PAGE_SIZE = 80


def message_link(chat_id, message_id, username=""):
    if username:
        return f"https://t.me/{username.lstrip('@')}/{message_id}"
    marked = str(chat_id)
    if marked.startswith("-100"):
        return f"https://t.me/c/{marked[4:]}/{message_id}"
    return None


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
    supports_samsung_models = True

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
        await self._trim_catalog(self.catalog_records("samsung_menu"), state_key="samsung_menu")
        return await super()._before_recreate_first()

    async def _catalog_entry(self, records, index, text, keyboard, state_key="catalog", *, verify=False):
        record = records[index] if index < len(records) else {}
        payload = {"chat_id": self.target, "text": text,
                   "reply_markup": {"inline_keyboard": keyboard}, "disable_web_page_preview": True}
        content_hash = digest(json.dumps([text, keyboard], ensure_ascii=False, sort_keys=True))
        changed = 0
        needs_edit = record.get("hash") != content_hash
        if record.get("id") and (needs_edit or verify):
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
        record.update({"hash": content_hash, "text": text})
        if state_key == "samsung_menu":
            record["keyboard"] = keyboard
        if index == len(records):
            records.append(record)
        else:
            records[index] = record
        self.save_catalog(records, state_key)
        if changed:
            await asyncio.sleep(max(0, self.settings.send_delay))
        return changed

    def _samsung_pages(self, pages):
        if not message_link(self.target, 1):
            return {}
        labels = physical_page_labels(pages)
        has_models = any(page_title(content).startswith("Samsung Galaxy ") for content in pages.values())
        if not has_models:
            return {}
        samsung = {}
        for (key, content), label in zip(pages.items(), labels):
            title = page_title(content)
            if title.startswith("Samsung Galaxy "):
                samsung[key] = label.removeprefix("Samsung ")
            elif title == "Samsung":
                sections = re.findall(r"<b>— (Samsung .*?) —</b>", content)
                label = " / ".join(dict.fromkeys(html.unescape(section).removeprefix("Samsung ") for section in sections))
                samsung[key] = label or "Другие устройства Samsung"
        return samsung

    async def _prepare_samsung_menu(self, count):
        records = self.catalog_records("samsung_menu")
        changes = 0
        if records and count:
            index = int(self.state.get("publication_probe_cursor", 0)) % min(len(records), count)
            saved = records[index]
            changes += await self._catalog_entry(
                records, index, saved["text"], saved.get("keyboard", []), "samsung_menu", verify=True
            )
        while len(records) < count:
            changes += await self._catalog_entry(records, len(records), SAMSUNG_MENU_TEXT, [], "samsung_menu")
        return records, changes

    async def _update_samsung_menu(self, samsung, records):
        manifest = self.state.get("published", {}).get("messages", {})
        changes = 0
        keys = list(samsung)
        count = (len(keys) + MENU_PAGE_SIZE - 1) // MENU_PAGE_SIZE
        for index in range(count):
            buttons = [
                {"text": samsung[key][:64], "url": message_link(self.target, manifest[key]["id"])}
                for key in keys[index * MENU_PAGE_SIZE:(index + 1) * MENU_PAGE_SIZE]
            ]
            rows = [buttons[start:start + 2] for start in range(0, len(buttons), 2)]
            text = SAMSUNG_MENU_TEXT
            if count > 1:
                text += f"\nСтраница {index + 1} из {count}"
                links = []
                if index > 0:
                    links.append({"text": "‹ Модели", "url": message_link(self.target, records[index - 1]["id"])})
                if index + 1 < count:
                    links.append({"text": "Модели ›", "url": message_link(self.target, records[index + 1]["id"])})
                rows.append(links)
            changes += await self._catalog_entry(records, index, text, rows, "samsung_menu")
        await self._trim_catalog(records, count, "samsung_menu")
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

    async def _update_catalog(self, pages, records, samsung, samsung_menu):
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
        samsung_added = False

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
            navigation.append({"order_key": title, "label": label, "page_key": key,
                               "message_id": int(manifest[key]["id"])})
            if key in samsung:
                if not samsung_added:
                    buttons.append({"text": "Samsung", "url": message_link(self.target, samsung_menu[0]["id"])})
                    samsung_added = True
            else:
                buttons.append({"text": label, "url": link})

        # Preserve the exact physical post order. The catalog is navigation to
        # those posts, so it must not reorder or rename them independently.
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
        await self._trim_catalog(self.catalog_records("samsung_menu"), state_key="samsung_menu")
        self.state.set("first_message", {})
        await self._clear_managed_price_posts()
        self.state.set("first_message_layout_version", 2)

    async def publish(self, pages):
        async with self.layout_lock:
            await self.ensure_target()
            await self._repair_first_message_layout_once()
            await self._ensure_first_message()
            samsung = self._samsung_pages(pages)
            menu_count = (len(samsung) + MENU_PAGE_SIZE - 1) // MENU_PAGE_SIZE
            samsung_menu, changes = await self._prepare_samsung_menu(menu_count)
            self._price_markups = {
                key: {"inline_keyboard": [[{"text": "‹ К выбору моделей",
                                           "url": message_link(self.target, samsung_menu[index // MENU_PAGE_SIZE]["id"])}]]}
                for index, key in enumerate(samsung)
            }
            # First publish/reorder every price page. Only then create or move the
            # navigation catalog, otherwise Telegram places it before later posts.
            try:
                changes += await super().publish(pages)
            finally:
                self._price_markups = {}
            changes += await self._update_samsung_menu(samsung, samsung_menu)
            count = 1
            records = await self._prepare_catalog(count)

            # Existing Telegram catalog messages may carry a hash produced by an
            # older button-layout algorithm.  Force one in-place keyboard rewrite
            # when this layout version changes; keep the same message ID.
            force_catalog = int(self.state.get("catalog_layout_version", 0) or 0) < 10
            if force_catalog:
                for record in records:
                    record["hash"] = ""
                self.save_catalog(records)

            changes += await self._update_catalog(pages, records, samsung, samsung_menu)
            if force_catalog:
                self.state.set("catalog_layout_version", 10)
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
