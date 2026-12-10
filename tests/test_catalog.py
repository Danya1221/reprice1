import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from catalog_publisher import CatalogPublisher, catalog_labels, page_title
from config import Settings
from control_catalog import CatalogController, block_id
from prices import merge_physical_order, parse_documents, physical_message_labels, physical_page_labels, render_blocks
from state import StateStore
from runtime import SyncService
from test_first_message import FakePinnedPublisher

def expected_catalog_titles(pages):
    return [
        title if len(title) <= 64 else title[:61].rstrip() + "…"
        for title in physical_page_labels(pages)
    ]



class FakeCatalogPublisher(CatalogPublisher):
    def __init__(self, state):
        super().__init__("TOKEN", -100777, state, Settings(send_delay=0))
        self.calls = []
        self.next_id = 100

    async def api(self, method, **payload):
        if method == "editMessageReplyMarkup":
            self.calls.append((method, payload))
            return True
        return await FakePinnedPublisher.api(self, method, **payload)


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(Path(self.temp.name) / "state.json")
        self.publisher = FakeCatalogPublisher(self.state)
        self.items = parse_documents(["iPhone 17 256 Black — 60000\nDyson HS08 — 40000\nAirPods 4 — 10000"]).items

    def tearDown(self):
        self.temp.cleanup()

    def pages(self, order=()):
        return render_blocks(self.items, Settings(), {"physical_order": order})

    def catalog_edit(self):
        return [payload for method, payload in self.publisher.calls
                if method == "editMessageText" and "КАТАЛОГ" in payload["text"]
                and payload.get("reply_markup")][-1]

    async def test_changed_page_key_reuses_message_and_updates_correct_button(self):
        first = {"old": "<b>Xiaomi • Google</b>\n\n<code>Xiaomi 15 — 48000</code>"}
        await self.publisher.publish(first)
        old_id = self.state.get("published")["messages"]["old"]["id"]
        old_catalog = self.state.get("catalog")["messages"][0]["id"]
        self.publisher.calls.clear()
        second = {"new": "<b>Xiaomi • Google • COROS</b>\n\n<code>Xiaomi 15 — 49000</code>"}
        await self.publisher.publish(second)
        self.assertEqual(self.state.get("published")["messages"]["new"]["id"], old_id)
        self.assertEqual(self.state.get("catalog")["messages"][0]["id"], old_catalog)
        self.assertFalse(any(method in {"sendMessage", "deleteMessage"} for method, _ in self.publisher.calls))
        button = self.catalog_edit()["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["url"], f"https://t.me/c/777/{old_id}")
        self.assertIn("COROS", button["text"])

    async def test_new_unrelated_section_reuses_existing_slot(self):
        await self.publisher.publish({"old": "<b>Dyson</b>\n\n<code>Dyson HS08 — 40000</code>"})
        old_id = self.state.get("published")["messages"]["old"]["id"]
        self.publisher.calls.clear()
        await self.publisher.publish({"new": "<b>Samsung</b>\n\n<code>Samsung S26 — 60000</code>"})
        new_id = self.state.get("published")["messages"]["new"]["id"]
        self.assertEqual(new_id, old_id)

    async def test_catalog_links_and_physical_post_order_follow_new_order(self):
        await self.publisher.publish(self.pages())
        before = {entry["id"] for entry in self.state.get("published")["messages"].values()}
        catalog_id = self.state.get("catalog")["messages"][0]["id"]
        self.assertGreater(catalog_id, max(before))
        self.publisher.calls.clear()
        pages = self.pages(["Dyson", "Apple", "iPhone 17"])
        await self.publisher.publish(pages)
        manifest = self.state.get("published")["messages"]
        self.assertEqual([manifest[key]["id"] for key in pages], sorted(entry["id"] for entry in manifest.values()))
        self.assertEqual(before, {entry["id"] for entry in manifest.values()})
        buttons = [b for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for b in row]
        expected = expected_catalog_titles(pages)
        self.assertEqual([b["text"] for b in buttons], expected)
        self.assertEqual(buttons[0]["url"], f"https://t.me/c/777/{manifest[next(iter(pages))]['id']}")
        self.assertFalse(any(method == "sendMessage" for method, _ in self.publisher.calls))

    async def test_scrambled_iphone_messages_are_reordered_into_existing_slots(self):
        pages = {f"iphone-{year}": f"<b>iPhone {year}</b>\n\n<code>iPhone {year} 256 Black — 60000</code>"
                 for year in (11, 16, 17, 18)}
        scrambled = {key: pages[key] for key in ("iphone-18", "iphone-16", "iphone-11", "iphone-17")}
        await self.publisher.publish(scrambled)
        old_ids = sorted(entry["id"] for entry in self.state.get("published")["messages"].values())
        self.publisher.calls.clear()
        await self.publisher.publish(pages)
        manifest = self.state.get("published")["messages"]
        self.assertEqual([manifest[key]["id"] for key in pages], old_ids)
        buttons = [b for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for b in row]
        self.assertEqual([b["url"] for b in buttons], [f"https://t.me/c/777/{ident}" for ident in old_ids])
        self.assertFalse(any(method == "sendMessage" for method, _ in self.publisher.calls))
        self.publisher.calls.clear()
        await self.publisher.publish(pages)
        self.assertFalse(any(method == "sendMessage" for method, _ in self.publisher.calls))

    async def test_order_editor_shows_published_buttons_even_when_cache_differs(self):
        pages = {
            "audio": "<b>Apple</b>\n\n<b>— AirPods —</b>\n\n<code>AirPods 4 — 10000</code>",
            "tablet": "<b>Apple</b>\n\n<b>— iPad —</b>\n\n<code>iPad Air — 60000</code>",
            "dyson": "<b>Dyson</b>\n\n<code>Dyson HS08 — 40000</code>",
        }
        await self.publisher.publish(pages)
        public = [button["text"] for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for button in row]
        service = SimpleNamespace(state=self.state, settings=Settings(), options=lambda: {},
                                  cached_items=lambda **kw: parse_documents(["Samsung S26 12/256 Black — 65000"]).items)
        controller = CatalogController("TOKEN", service, [42])
        controller.send = AsyncMock()
        await controller.show_order(42, 42)
        rows = controller.send.await_args.args[2]["inline_keyboard"]
        controls = [button for row in rows for button in row if button["callback_data"].startswith("order:select:")]
        self.assertEqual([button["text"].split(". ", 1)[1] for button in controls], public)
        self.assertEqual(controller.known_blocks(), ["Apple", "Apple · 2", "Dyson"])
        controller.order_selected[42] = "Apple · 2"
        order, _ = controller._move_selected_to(42, 1)
        self.assertEqual(order[0], "Apple · 2")
        self.publisher.calls.clear()
        await self.publisher.publish(pages)
        self.assertFalse(any(method == "sendMessage" for method, _ in self.publisher.calls))

    async def test_new_iphone_generation_keeps_single_smartphone_post_and_links(self):
        service = SyncService(None, Settings(send_delay=0), self.state)
        service.publisher = self.publisher
        await service.render(items=self.items)
        original_ids = {entry["id"] for entry in self.state.get("published")["messages"].values()}
        items = self.items + parse_documents(["iPhone 18 256 Blue — 150000"]).items
        self.publisher.calls.clear()
        await service.render(items=items)

        manifest = self.state.get("published")["messages"]
        self.assertEqual(original_ids, {entry["id"] for entry in manifest.values()})
        slots = {page_title(entry["content"]): entry for entry in manifest.values()}
        self.assertEqual(set(slots), {"Бытовая техника", "Наушники", "iPhone"})
        self.assertFalse(self.publisher.catalog_records("model_menus"))
        self.assertFalse(any(method == "sendMessage" for method, _ in self.publisher.calls))
        catalog = self.state.get("catalog")["messages"][0]
        self.assertEqual(slots["iPhone"]["reply_markup"]["inline_keyboard"][-1], [{
            "text": "‹ К каталогу", "url": f"https://t.me/c/777/{catalog['id']}",
        }])
        self.assertIn("iPhone 17", slots["iPhone"]["content"])
        self.assertIn("iPhone 18", slots["iPhone"]["content"])

    async def test_new_price_page_moves_catalog_to_end_without_notification(self):
        service = SyncService(None, Settings(send_delay=0), self.state)
        service.publisher = self.publisher
        service.set_option("physical_order", ["Dyson", "Apple", "iPhone 17"])
        await service.render(items=self.items)
        catalog_id = self.state.get("catalog")["messages"][0]["id"]
        self.publisher.calls.clear()
        rows = [f"iPhone 18 256 Color{index:03d} — {150000 + index}" for index in range(100)]
        items = self.items + parse_documents(["\n".join(rows)]).items
        await service.render(items=items)
        new_catalog_id = self.state.get("catalog")["messages"][0]["id"]
        self.assertNotEqual(new_catalog_id, catalog_id)
        self.assertGreater(new_catalog_id, max(entry["id"] for entry in self.state.get("published")["messages"].values()))
        sends = [p for method, p in self.publisher.calls if method == "sendMessage"]
        self.assertEqual(len(sends), 3)
        self.assertTrue(all(p.get("disable_notification") for p in sends))
        self.assertTrue(any("КАТАЛОГ" in p["text"] for p in sends))
        self.assertTrue(any(method == "deleteMessage" and p.get("message_id") == catalog_id
                            for method, p in self.publisher.calls))
        for menu in self.state.get("model_menus")["messages"]:
            self.assertEqual(menu["keyboard"][-1], [{
                "text": "‹ К каталогу", "url": f"https://t.me/c/777/{new_catalog_id}",
            }])
        for post in self.state.get("published")["messages"].values():
            if page_title(post["content"]) in {"Наушники", "Бытовая техника"}:
                self.assertEqual(post["reply_markup"]["inline_keyboard"][-1], [{
                    "text": "‹ К каталогу", "url": f"https://t.me/c/777/{new_catalog_id}",
                }])
        self.publisher.calls.clear()
        await service.render(items=items)
        self.assertFalse(any(method == "sendMessage" for method, _ in self.publisher.calls))

    async def test_additional_samsung_page_follows_existing_samsung_pages(self):
        self.assertEqual(
            merge_physical_order(["Dyson", "Samsung", "Samsung · 2", "Apple"],
                                 ["Dyson", "Samsung", "Samsung · 2", "Samsung · 3", "Apple"]),
            ["Dyson", "Samsung", "Samsung · 2", "Samsung · 3", "Apple"],
        )
        self.assertEqual(
            merge_physical_order(["Samsung · 2", "Dyson", "Samsung", "Apple"],
                                 ["Dyson", "Samsung", "Samsung · 2", "Samsung · 3", "Apple"]),
            ["Samsung · 2", "Dyson", "Samsung", "Samsung · 3", "Apple"],
        )

    async def test_failed_publication_does_not_save_new_order(self):
        service = SyncService(None, Settings(send_delay=0), self.state)
        service.set_option("physical_order", ["Dyson", "Apple", "iPhone 17"])
        service.publisher = self.publisher
        service.publisher.publish = AsyncMock(side_effect=RuntimeError("offline"))
        items = self.items + parse_documents(["iPhone 18 256 Blue — 150000"]).items
        with self.assertRaises(RuntimeError):
            await service.render(items=items)
        self.assertEqual(service.options()["physical_order"], ["Dyson", "Apple", "iPhone 17"])

    async def test_moved_duplicate_apple_page_keeps_catalog_name_and_link(self):
        items = parse_documents(["\n".join(
            f"AirPods Pro 3 Color{i:03d} — {20000 + i}" for i in range(110)
        )]).items
        original = render_blocks(items, Settings())
        await self.publisher.publish(original)
        original_buttons = [button for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for button in row]
        labels = physical_page_labels(original)
        second_key = list(original)[labels.index("Apple · 2")]
        pages = render_blocks(items, Settings(), {"physical_order": ["Apple · 2", "Apple", *labels[2:]]})
        await self.publisher.publish(pages)
        manifest = self.state.get("published")["messages"]
        buttons = [button for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for button in row]
        self.assertEqual(buttons[0]["text"], original_buttons[1]["text"])
        self.assertEqual(buttons[0]["url"], f"https://t.me/c/777/{manifest[second_key]['id']}")
        self.assertEqual(manifest[second_key]["content"], original[second_key])

    async def test_iphone18_catalog_button_appears_automatically(self):
        items = parse_documents([
            "iPhone 18 256 Blue — 150000\n"
            "iPhone 18 Pro 256 Orange — 180000"
        ]).items
        pages = render_blocks(items, Settings())
        await self.publisher.publish(pages)
        buttons = [b for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for b in row]
        labels = [button["text"] for button in buttons]
        self.assertEqual(labels, ["iPhone 18"])

    async def test_split_iphone17_pro_max_keeps_every_catalog_link(self):
        source = "\n".join(
            f"iPhone 17 Pro Max 256 Color{i:03d} — {100000 + i}"
            for i in range(140)
        )
        items = parse_documents([source]).items
        pages = render_blocks(items, Settings())
        promax_pages = [
            content for content in pages.values()
            if "— iPhone 17 Pro Max —" in content
        ]
        self.assertGreaterEqual(len(promax_pages), 2)

        await self.publisher.publish(pages)
        buttons = [
            button
            for row in self.catalog_edit()["reply_markup"]["inline_keyboard"]
            for button in row
            if button["text"].startswith("iPhone 17 Pro Max")
        ]
        self.assertEqual(len(buttons), len(promax_pages))
        self.assertEqual(buttons[0]["text"], "iPhone 17 Pro Max")
        self.assertEqual(buttons[1]["text"], "iPhone 17 Pro Max · 2")
        self.assertEqual(len({button["url"] for button in buttons}), len(buttons))

    async def test_catalog_buttons_change_in_same_publish_when_page_family_changes(self):
        first = {"old:0": "<b>Honor</b>\n\n<code>Honor 400 — 30000</code>"}
        await self.publisher.publish(first)
        message_id = next(iter(self.state.get("published")["messages"].values()))["id"]
        self.publisher.calls.clear()
        second = {"new:0": "<b>Samsung</b>\n\n<b>— Samsung S26 —</b>\n<code>S26 12/256 — 65000</code>"}
        await self.publisher.publish(second)
        manifest = self.state.get("published")["messages"]
        self.assertEqual(next(iter(manifest.values()))["id"], message_id)
        buttons = [b for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for b in row]
        self.assertEqual([b["text"] for b in buttons], ["Samsung"])
        self.assertFalse(any(method == "sendMessage" for method, _ in self.publisher.calls))

    async def test_existing_price_slots_stay_prices_and_catalog_is_last(self):
        await self.publisher.ensure_target()
        self.state.set("published", {"binding": self.publisher.binding(), "messages": {
            "old:0": {"id": 20, "content": "old"}, "old:1": {"id": 21, "content": "old2"}}})
        await self.publisher.publish(self.pages())
        entries = self.state.get("published")["messages"].values()
        self.assertEqual(len(entries), len(self.pages()))
        price_ids = [entry["id"] for entry in entries]
        self.assertIn(20, price_ids)
        self.assertIn(21, price_ids)
        self.assertGreater(self.state.get("catalog")["messages"][0]["id"], max(price_ids))

    async def test_catalog_stays_compact_even_with_many_price_blocks(self):
        pages = {f"block{i}:0": f"<b>Device {i}</b>\n\n<code>Device {i} — 1000</code>" for i in range(12)}
        await self.publisher.publish(pages)
        records = self.state.get("catalog")["messages"]
        self.assertEqual(len(records), 1)
        edit = self.catalog_edit()
        buttons = [b for row in edit["reply_markup"]["inline_keyboard"] for b in row]
        self.assertEqual([b["text"] for b in buttons], [f"Device {i}" for i in range(12)])
        self.assertTrue(all(len(row) <= 2 for row in edit["reply_markup"]["inline_keyboard"]))

    async def test_catalog_is_never_pinned(self):
        await self.publisher.publish(self.pages())
        self.assertFalse(any(method == "pinChatMessage" for method, _ in self.publisher.calls))
        record = self.state.get("catalog")["messages"][0]
        self.assertNotIn("pinned", record)

    async def test_custom_intro_is_only_pin_and_catalog_is_last(self):
        await self.publisher.set_first_message("Гарантия и выдача")
        first = self.state.get("first_message")["id"]
        await self.publisher.publish(self.pages())
        price_ids = [entry["id"] for entry in self.state.get("published")["messages"].values()]
        catalog_id = self.state.get("catalog")["messages"][0]["id"]
        self.assertLess(first, min(price_ids))
        self.assertGreater(catalog_id, max(price_ids))
        pins = [payload["message_id"] for method, payload in self.publisher.calls if method == "pinChatMessage"]
        self.assertEqual(pins, [first])
        self.assertEqual(self.state.get("first_message_text"), "Гарантия и выдача")

    async def test_old_pinned_catalog_is_rebuilt_last(self):
        await self.publisher.publish(self.pages())
        record = self.state.get("catalog")["messages"][0]
        old_id = record["id"]
        record["pinned"] = True
        self.state.set("catalog", {"binding": self.publisher.binding(), "messages": [record]})
        self.publisher.calls.clear()
        await self.publisher.publish(self.pages())
        new_id = self.state.get("catalog")["messages"][0]["id"]
        price_ids = [entry["id"] for entry in self.state.get("published")["messages"].values()]
        self.assertNotEqual(old_id, new_id)
        self.assertGreater(new_id, max(price_ids))
        self.assertTrue(any(method == "deleteMessage" and payload.get("message_id") == old_id
                            for method, payload in self.publisher.calls))
        self.assertFalse(any(method == "pinChatMessage" for method, _ in self.publisher.calls))

    async def test_restart_keeps_order_ids_and_catalog_without_resending(self):
        await self.publisher.publish(self.pages(["Dyson"]))
        state = StateStore(self.state.path)
        restarted = FakeCatalogPublisher(state)
        await restarted.publish(self.pages(["Dyson"]))
        self.assertFalse(any(method == "sendMessage" for method, _ in restarted.calls))
        self.assertEqual(self.state.get("published"), state.get("published"))

    async def test_pin_failure_of_custom_intro_does_not_send_second_intro(self):
        real = self.publisher.api
        async def denied(method, **kwargs):
            if method == "pinChatMessage":
                raise RuntimeError("CHAT_ADMIN_REQUIRED")
            return await real(method, **kwargs)
        self.publisher.api = denied
        with self.assertRaises(RuntimeError):
            await self.publisher.set_first_message("Гарантия")
        ident = self.state.get("first_message")["id"]
        self.publisher.calls.clear()
        with self.assertRaises(RuntimeError):
            await self.publisher.set_first_message("Гарантия")
        self.assertEqual(ident, self.state.get("first_message")["id"])
        self.assertFalse(any(method == "sendMessage" for method, _ in self.publisher.calls))

    async def test_saved_first_message_is_rebuilt_before_prices_after_layout_repair(self):
        await self.publisher.ensure_target()
        binding = self.publisher.binding()
        self.state.set("first_message_text", "Гарантия и выдача")
        self.state.set("first_message", {
            "binding": binding, "chat_id": -100777, "id": 50,
            "hash": "old", "text": "Гарантия и выдача", "pinned": True,
        })
        self.state.set("catalog", {
            "binding": binding, "messages": [{"id": 50, "hash": "catalog", "pinned": True}],
        })
        self.state.set("published", {
            "binding": binding, "messages": {"old:0": {"id": 60, "hash": "x", "content": "old"}},
        })

        await self.publisher.publish(self.pages())

        first = self.state.get("first_message")["id"]
        price_ids = [entry["id"] for entry in self.state.get("published")["messages"].values()]
        catalog = self.state.get("catalog")["messages"][0]["id"]
        self.assertLess(first, min(price_ids))
        self.assertGreater(catalog, max(price_ids))
        self.assertEqual(self.state.get("first_message_layout_version"), 2)
        self.assertTrue(any(method == "pinChatMessage" and payload.get("message_id") == first
                            for method, payload in self.publisher.calls))

    async def test_mac_mini_uses_apple_catalog_button(self):
        items = parse_documents(["Mac mini M4 16/256 Silver — 68800"]).items
        pages = render_blocks(items, Settings())
        content = next(iter(pages.values()))
        self.assertTrue(content.startswith("<b>Apple</b>"))
        await self.publisher.publish(pages)
        buttons = [button for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for button in row]
        self.assertEqual([button["text"] for button in buttons], ["Apple"])

    async def test_catalog_layout_version_forces_existing_keyboard_edit(self):
        items = parse_documents(["Mac mini M4 16/256 Silver — 68800"]).items
        pages = render_blocks(items, Settings())
        await self.publisher.publish(pages)
        catalog_id = self.state.get("catalog")["messages"][0]["id"]
        self.state.set("catalog_layout_version", 4)
        self.publisher.calls.clear()
        await self.publisher.publish(pages)
        self.assertEqual(self.state.get("catalog")["messages"][0]["id"], catalog_id)
        self.assertEqual(self.state.get("catalog_layout_version"), 10)
        edits = [payload for method, payload in self.publisher.calls if method == "editMessageText" and payload.get("reply_markup")]
        self.assertTrue(edits)
        buttons = [button for row in edits[-1]["reply_markup"]["inline_keyboard"] for button in row]
        self.assertEqual([button["text"] for button in buttons], ["Apple"])
        self.assertFalse(any(method == "sendMessage" for method, _ in self.publisher.calls))

    async def test_two_physical_apple_posts_get_actual_customer_labels(self):
        pages = {
            "apple-one:0": (
                "<b>Apple</b>\n\n"
                "<b>— AirPods —</b>\n\n<code>AirPods Pro 3 — 20000</code>"
            ),
            "apple-two:0": (
                "<b>Apple</b>\n\n"
                "<b>— iPad —</b>\n\n<code>iPad Air 11 — 60000</code>"
            ),
        }
        await self.publisher.publish(pages)
        manifest = self.state.get("published")["messages"]
        buttons = [
            button
            for row in self.catalog_edit()["reply_markup"]["inline_keyboard"]
            for button in row
        ]
        self.assertEqual(
            [button["text"] for button in buttons],
            ["AirPods", "iPad"],
        )
        self.assertEqual(
            buttons[0]["url"],
            f"https://t.me/c/777/{manifest['apple-one:0']['id']}",
        )
        self.assertEqual(
            buttons[1]["url"],
            f"https://t.me/c/777/{manifest['apple-two:0']['id']}",
        )

    async def test_split_apple_buttons_describe_their_real_contents(self):
        pages = {
            "apple-audio-watch:0": (
                "<b>Apple</b>\n\n"
                "<b>— AirPods —</b>\n\n<code>AirPods Pro 3 — 20000</code>\n\n\n"
                "<b>— Apple Watch —</b>\n\n<code>Apple Watch Ultra 3 — 70000</code>"
            ),
            "apple-ipad-mac:0": (
                "<b>Apple</b>\n\n"
                "<b>— iPad —</b>\n\n<code>iPad Air 11 — 60000</code>\n\n\n"
                "<b>— MacBook / iMac —</b>\n\n<code>MacBook Air M5 — 120000</code>"
            ),
        }
        await self.publisher.publish(pages)
        manifest = self.state.get("published")["messages"]
        buttons = [
            button
            for row in self.catalog_edit()["reply_markup"]["inline_keyboard"]
            for button in row
        ]
        self.assertEqual(
            [button["text"] for button in buttons],
            ["AirPods / Apple Watch", "iPad / MacBook"],
        )
        self.assertEqual(
            buttons[0]["url"],
            f"https://t.me/c/777/{manifest['apple-audio-watch:0']['id']}",
        )
        self.assertEqual(
            buttons[1]["url"],
            f"https://t.me/c/777/{manifest['apple-ipad-mac:0']['id']}",
        )

    async def test_samsung_series_share_one_compact_catalog_button(self):
        items = parse_documents(["""Samsung
A56 8/256 Black — 35000
S26 12/256 Black — 65000
Z Fold 7 12/256 Black — 120000"""]).items
        pages = render_blocks(items, Settings())
        await self.publisher.publish(pages)
        edit = self.catalog_edit()
        buttons = [button for row in edit["reply_markup"]["inline_keyboard"] for button in row]
        samsung = [button for button in buttons if button["text"] == "Samsung"]
        self.assertEqual(len(samsung), 1)
        self.assertTrue(samsung[0].get("url"))

    async def test_channel_samsung_menu_links_to_each_price_post_once_and_each_links_back(self):
        entries = [
            "Samsung Galaxy A56 8/256 Black — 35000",
            "Samsung Galaxy Z Fold 7 12/256 Black — 120000",
            "Samsung Galaxy S26 Ultra 12/512 Black — 90000",
            *(f"Samsung Galaxy S26 12/256 Color{index} — {65000 + index}" for index in range(100)),
        ]
        items = parse_documents(["\n".join(entries)]).items
        service = SyncService(None, Settings(), self.state)
        service.publisher = self.publisher
        count, _ = await service.render(items=items)
        self.assertEqual(count, len(entries))
        menu = self.state.get("model_menus")["messages"][0]
        menu_link = f"https://t.me/c/777/{menu['id']}"
        root = self.catalog_edit()["reply_markup"]["inline_keyboard"]
        self.assertEqual(root, [[{"text": "Смартфоны", "url": menu_link}]])
        manifest = self.state.get("published")["messages"]
        buttons = {button["text"]: button["url"] for row in menu["keyboard"][:-1] for button in row}
        self.assertEqual(len(buttons), len(manifest))
        self.assertTrue(any("Galaxy S26" in label for label in buttons))
        self.assertEqual(len(buttons), len(set(buttons.values())))
        self.assertEqual(set(buttons.values()), {f"https://t.me/c/777/{row['id']}" for row in manifest.values()})
        self.assertEqual(sum(row["content"].count("<code>") for row in manifest.values()), len(entries))
        for row in manifest.values():
            self.assertEqual(row["reply_markup"], {
                "inline_keyboard": [[{"text": "‹ К разделу", "url": menu_link}]],
            })

        old_menu_id = menu["id"]
        original_api = self.publisher.api

        async def deleted_menu(method, **payload):
            if method == "editMessageText" and payload["message_id"] == old_menu_id:
                raise RuntimeError("Bad Request: message to edit not found")
            return await original_api(method, **payload)

        self.publisher.api = deleted_menu
        await service.render(items=items)
        new_menu = self.state.get("model_menus")["messages"][0]
        self.assertNotEqual(new_menu["id"], old_menu_id)
        latest = self.state.get("published")["messages"]
        for row in latest.values():
            self.assertEqual(row["reply_markup"]["inline_keyboard"][0][0]["url"],
                             f"https://t.me/c/777/{new_menu['id']}")

    async def test_single_price_post_replaces_old_menu_with_duplicate_destinations(self):
        items = parse_documents(["Nothing Phone 4a 8/256 Black — 35000\n"
                                 "Nothing Phone 4a 8/256 Blue — 36000\n"
                                 "Nothing Phone 4b 8/256 White — 40000\n"
                                 "Nothing Phone 4b 8/256 Black — 41000"]).items
        pages = render_blocks(items, Settings(), model_catalog=True)
        self.publisher.next_id += 1
        old_menu_id = self.publisher.next_id
        await self.publisher.publish(pages)
        catalog = self.state.get("catalog")["messages"][0]
        old_post = next(iter(self.state.get("published")["messages"].values()))
        old_url = f"https://t.me/c/777/{old_post['id']}"
        self.publisher.save_catalog([{
            "id": old_menu_id, "text": "Nothing\nВыбери модель", "hash": "old",
            "keyboard": [[{"text": name, "url": old_url} for name in ("Phone 4a", "Phone 4b")]],
        }], "model_menus")

        await self.publisher.publish(pages)

        self.assertFalse(self.publisher.catalog_records("model_menus"))
        self.assertEqual(self.catalog_edit()["reply_markup"]["inline_keyboard"],
                         [[{"text": "Смартфоны", "url": f"https://t.me/c/777/{old_menu_id}"}]])
        post = next(iter(self.state.get("published")["messages"].values()))
        self.assertEqual(post["id"], old_menu_id)
        self.assertEqual(post["reply_markup"]["inline_keyboard"], [[{
            "text": "‹ К каталогу", "url": f"https://t.me/c/777/{catalog['id']}",
        }]])
        self.assertTrue(any(method == "deleteMessage" and payload["message_id"] == old_post["id"]
                            for method, payload in self.publisher.calls))

    async def test_models_stay_contiguous_by_brand_after_migrating_scrambled_posts(self):
        old_pages = {
            "samsung-a": "<b>Samsung</b>\n\n<code>Samsung A56 — 35000</code>",
            "iphone-17": "<b>iPhone 17</b>\n\n<code>iPhone 17 — 60000</code>",
            "xiaomi-17": "<b>Xiaomi</b>\n\n<code>Xiaomi 17 — 70000</code>",
            "samsung-s": "<b>Samsung</b>\n\n<code>Samsung S26 — 65000</code>",
            "iphone-18": "<b>iPhone 18</b>\n\n<code>iPhone 18 — 90000</code>",
        }
        await self.publisher.publish(old_pages)
        service = SyncService(None, Settings(), self.state)
        service.publisher = self.publisher
        service.set_option("physical_order", ["Samsung Galaxy A56", "iPhone 17", "Xiaomi 17",
                                              "Samsung Galaxy S26", "iPhone 18", "Xiaomi 17 Ultra"])
        items = parse_documents(["""Samsung Galaxy A56 8/256 Black — 35000
iPhone 17 256 Black — 60000
Xiaomi 17 12/256 Black — 70000
Xiaomi 17 12/256 White — 71000
Samsung Galaxy S26 12/256 Black — 65000
iPhone 18 256 Silver — 90000
Xiaomi 17 Ultra 16/512 Black — 100000
Xiaomi 17 Ultra 16/512 White — 101000"""]).items
        published_count, _ = await service.render(items=items)
        self.assertEqual(published_count, len(items))
        navigation = self.state.get("published_navigation")["entries"]
        self.assertEqual([entry["brand"] for entry in navigation], ["iPhone", "Samsung", "Xiaomi"])
        self.assertEqual([entry["category"] for entry in navigation], ["Смартфоны"] * 3)
        menu = self.publisher.catalog_records("model_menus")[0]
        menu_url = f"https://t.me/c/777/{menu['id']}"
        root = [button for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for button in row]
        self.assertEqual(root, [{"text": "Смартфоны", "url": menu_url}])
        self.assertEqual([row[0]["text"] for row in menu["keyboard"][:-1]], ["iPhone", "Samsung", "Xiaomi"])
        self.assertEqual([row[0]["url"] for row in menu["keyboard"][:-1]],
                         [f"https://t.me/c/777/{entry['message_id']}" for entry in navigation])
        self.assertEqual([entry["message_id"] for entry in navigation], sorted(entry["message_id"] for entry in navigation))
        for entry in navigation:
            post = self.state.get("published")["messages"][entry["page_key"]]
            self.assertEqual(post["reply_markup"]["inline_keyboard"], [[{
                "text": "‹ К разделу", "url": menu_url,
            }]])
        await self.publisher.hide_existing()
        self.assertEqual(self.publisher.catalog_records("model_menus"), [menu])
        self.assertTrue(all("Продажи закрыты" in entry["content"]
                            for entry in self.state.get("published")["messages"].values()))

    async def test_small_models_share_a_post_and_redmi_pad_aliases_merge(self):
        items = parse_documents(['''Redmi Pad 2 11" 4/256 Wi-Fi Lavander Purple 🇷🇺 — 17700
Redmi Pad 2 4/256 Wi-Fi 11 Purple 🇷🇺 — 17800
Redmi Pad 2 11" 4/256 Wi-Fi Mint Green 🇷🇺 — 17700
Redmi Pad 2 4/256 Wi-Fi 11 Green 🇷🇺 — 17900
Redmi Pad 2 11" 8/256 Wi-Fi G.Gray 🇪🇺 — 19300
Redmi Pad 2 8/256 Wi-Fi 11 Gray 🇪🇺 — 19400
Redmi Pad 2 4/64 LTE 9.7 Gray 🇷🇺 — 15700
Redmi Pad 2 4/256 LTE 11Green 🇷🇺 — 20400
TWS Soundcore Q21i NC Black — 2900
TWS Soundcore R60i NC Blue — 3200
TWS Soundcore Space 2 White — 6400
TWS Soundcore Sport X20 White — 4800''']).items
        service = SyncService(None, Settings(), self.state)
        service.publisher = self.publisher
        count, _ = await service.render(items=items)
        self.assertEqual(count, 9)
        published = self.state.get("published")["messages"]
        self.assertEqual(len(published), 2)
        by_brand = {page_title(entry["content"]): entry["content"] for entry in published.values()}
        redmi = by_brand["Планшеты"]
        for value in ("Lavender Purple", "Mint Green", "Graphite Gray", "9.7&quot; 4/64 LTE", "4/256 LTE"):
            self.assertIn(value, redmi)
        for value in ("17 800", "17 900", "19 400"):
            self.assertNotIn(value, redmi)
        for name in ("Soundcore Q21i", "Soundcore R60i", "Soundcore Space 2", "Soundcore Sport X20"):
            self.assertIn(name, by_brand["Наушники"])

    async def test_thin_brands_share_sections_and_short_models_need_no_extra_headings(self):
        items = parse_documents(['''JBL Flip 7 Black — 8000
JBL Flip 7 Blue — 8000
TWS Soundcore Q21i NC Black — 2900
TWS Soundcore R60i NC Blue — 3200
Canon EOS R50 Black — 60000
Garmin Forerunner 970 Soft Gold — 49000
Samsung Galaxy A56 8/256 Black — 35000
iPhone 17 256 Black — 60000''']).items
        service = SyncService(None, Settings(), self.state)
        service.publisher = self.publisher
        count, _ = await service.render(items=items)
        self.assertEqual(count, 8)
        contents = {page_title(entry["content"]): entry["content"]
                    for entry in self.state.get("published")["messages"].values()}
        self.assertEqual(set(contents), {"Колонки и звук", "Наушники", "Фото и видео",
                                         "Часы и браслеты", "Samsung", "iPhone"})
        self.assertEqual(contents["Колонки и звук"].count("<code>"), 2)
        self.assertEqual(contents["Наушники"].count("<code>"), 2)
        self.assertIn("JBL Flip 7", contents["Колонки и звук"])
        self.assertIn("Soundcore Q21i", contents["Наушники"])
        self.assertNotIn("<b>—", contents["Колонки и звук"])
        self.assertNotIn("<b>—", contents["Наушники"])

    async def test_previously_miscellaneous_brands_use_specific_sections(self):
        items = parse_documents(['''Baseus PicoGo AM31 5000 🇷🇺 — 2 500
Baseus PowerBank 6000 🇷🇺 — 2 500
COROS Heart Rate Monitor HR31 lime 🇬🇧 — 9 500
Oura Ring Ring 5 Gold 7 (открыто) 🇦🇪 — 65 500
70mai Dash Cam A200 Set 🇷🇺 — 6 500
Amazon Kindle Colorsoft Signature Edition (12th Gen, 2024) 16GB Metallic Black — 21 800
Infinix Hot 70 8/256 Black 🇷🇺 — 21 800
SilverStone F1 Hybrid UNO Sport Wi-Fi 🇷🇺 — 14 500
Sony WH-1000XM5 Black 🇦🇪 — 18 200
Sony WH-1000XM5 Silver 🇦🇪 — 18 200
Sony WH-1000XM6 P.Silver дефект коробки — 24 300''']).items
        service = SyncService(None, Settings(), self.state)
        service.publisher = self.publisher
        self.assertEqual((await service.render(items=items))[0], 11)
        contents = {page_title(entry["content"]): entry["content"]
                    for entry in self.state.get("published")["messages"].values()}
        expected = {
            "Аксессуары": ("Baseus PicoGo AM31", "Baseus Power Bank 6000"),
            "Часы и браслеты": ("COROS Heart Rate Monitor HR31 Lime", "Oura Ring 5 Gold 7 (открыто)"),
            "Автоэлектроника": ("70mai Dash Cam A200", "SilverStone F1 Hybrid UNO"),
            "Электронные книги": ("Kindle Colorsoft",),
            "Смартфоны": ("Infinix Hot 70",),
            "Наушники": ("Sony WH-1000XM5", "дефект коробки"),
        }
        self.assertEqual(set(contents), set(expected))
        for section, titles in expected.items():
            for title in titles:
                self.assertIn(title, contents[section])
        root = [button["text"] for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for button in row]
        self.assertEqual(set(root), set(expected))

    async def test_catalog_lists_product_types_and_gaming_post_groups_console_vr_games_and_accessories(self):
        items = parse_documents(["""Oculus Quest 3 512 — 56000
Xbox 🎮 Геймпад Carbon Black — 5500
Xbox 🎮 Геймпад Robot White — 5500
🎮 Геймпад Xbox Heart Breaker — 6000
GTA 6 🇦🇪 — 7600
PlayStation 5 Slim Digital 825GB — 75000
Nintendo Switch 2 — 45000
Nintendo Case — 4500
Sony WH-1000XM5 Black — 18200
AirPods 4 — 10000
Samsung Galaxy Buds 4 Pro Silver — 17500
Samsung Galaxy S26 12/256 Black — 65000
Samsung Galaxy Tab S11 8/256 Wi-Fi Gray — 48000
Google Pixel Watch 5 Wi-Fi 45mm Matte Black Aluminum Case/Obsidian Active Band — 35500
Lenovo Legion Y70 12/256 Black — 40000
Xiaomi Book Pro 14 Ultra 16/512 Gray — 77000
Xiaomi Sound Speaker Outdoor 30W — 3000"""]).items
        service = SyncService(None, Settings(), self.state)
        service.publisher = self.publisher
        self.assertEqual((await service.render(items=items))[0], 17)
        manifest = self.state.get("published")["messages"]
        pages = {page_title(post["content"]): post for post in manifest.values()}
        root = [button for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for button in row]
        self.assertEqual([button["text"] for button in root], ["Смартфоны", "Планшеты", "Ноутбуки и ПК",
                          "Часы и браслеты", "Наушники", "Колонки и звук", "Приставки и игры"])
        gaming = pages["Приставки и игры"]
        self.assertEqual(root[-1]["url"], f"https://t.me/c/777/{gaming['id']}")
        body = gaming["content"]
        headings = [body.index(f"<b>— {label} —</b>") for label in (
            "Приставки", "VR-шлемы", "Игры", "Геймпады и аксессуары",
        )]
        self.assertEqual(headings, sorted(headings))
        self.assertIn("PlayStation 5 Slim Digital", body[headings[0]:headings[1]])
        self.assertIn("Nintendo Switch 2", body[headings[0]:headings[1]])
        self.assertIn("Quest 3", body[headings[1]:headings[2]])
        self.assertIn("GTA 6", body[headings[2]:headings[3]])
        self.assertIn("Геймпад", body[headings[3]:])
        self.assertIn("Nintendo Case", body[headings[3]:])
        self.assertNotIn("🎮", body)
        self.assertEqual(pages["Наушники"]["content"].count("<code>"), 3)
        self.assertIn("Xiaomi Book Pro", pages["Ноутбуки и ПК"]["content"])
        self.assertIn("Pixel Watch 5", pages["Часы и браслеты"]["content"])

    async def test_xiaomi_connectivity_stays_in_tablet_rows_and_charging_items_are_accessories(self):
        items = parse_documents(['''Xiaomi Pad Mini 12/512 Gray 🇪🇺 — 43 000
Xiaomi Power Bank 3 10000 2USB Silver PB100DZM — 2 200
Xiaomi 🔉Sound Speaker Outdoor 30W 🇷🇺 — 3 000
Xiaomi 17T 12/256 Black 🇪🇺 — 43 400
Xiaomi Pad 8 11.2" 8/256 Wi-Fi Blue 🇪🇺 — 38 300
Xiaomi Pad 8 11.2" 8/256 Wi-Fi Green 🇪🇺 — 38 300
Xiaomi 18 Pro Max 5G 12/256 Black 🇷🇺 — 109 400
🔌Xiaomi 120W HyperCharge Combo MDY-13-EE — 2 800
🔌Xiaomi 90W HyperCharge Combo MDY-15-EK) — 2 400
🔌Xiaomi USB Type-C to Type-C 1.5m — 1 300''']).items
        service = SyncService(None, Settings(), self.state)
        service.publisher = self.publisher
        self.assertEqual((await service.render(items=items))[0], 10)
        contents = {page_title(entry["content"]): entry["content"]
                    for entry in self.state.get("published")["messages"].values()}
        xiaomi = contents["Планшеты"]
        accessories = contents["Аксессуары"]
        self.assertNotIn("<b>Wi-Fi</b>", xiaomi)
        self.assertNotIn("Связь не указана", xiaomi)
        self.assertIn("Wi-Fi Blue", xiaomi)
        self.assertIn("Wi-Fi Green", xiaomi)
        self.assertIn("Xiaomi Pad Mini 12/512 Gray", xiaomi)
        self.assertIn("Xiaomi Sound Speaker Outdoor", contents["Колонки и звук"])
        self.assertIn("Xiaomi 17T 12/256 Black", contents["Смартфоны"])
        for code in ("MDY-13-EE", "MDY-15-EK", "USB Type-C to Type-C"):
            self.assertIn(code, accessories)
            self.assertNotIn(code, xiaomi)
        self.assertNotIn("MDY-15-EK)", accessories)

    async def test_catalog_keeps_base_groups_compact_and_iphone_models_direct(self):
        items = parse_documents(["""iPhone 16 128 Black — 60000
iPhone 16 Plus 128 Black — 70000
iPhone 16 Pro 256 Black — 80000
Apple Watch Ultra 3 49mm Black — 70000
Samsung A57 8/256 Blue — 32000
Xiaomi 15 12/256 White — 48000
Oura Ring 4 Silver — 35000
Bose Onyx 9 Black — 30000
DJI Osmo Pocket 4 — 45000
PlayStation 5 Pro — 70000
Dyson HS08 — 40000"""]).items
        pages = render_blocks(items, Settings())
        await self.publisher.publish(pages)
        buttons = [button for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for button in row]
        labels = [button["text"] for button in buttons]
        expected = expected_catalog_titles(pages)
        self.assertEqual(labels, expected)
        for invented in ["Смартфоны", "Часы / носимое", "Аудио", "Фото / видео", "Игры", "Другое"]:
            self.assertNotIn(invented, labels)

    async def test_paired_iphone_models_share_one_generation_button(self):
        items = parse_documents(["iPhone 16 128 Black — 60000\niPhone 16 Plus 128 Pink — 70000"]).items
        pages = render_blocks(items, Settings())
        await self.publisher.publish(pages)
        manifest = self.state.get("published")["messages"]
        self.assertEqual(len(manifest), 1)
        message_id = next(iter(manifest.values()))["id"]
        buttons = [button for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for button in row]
        self.assertEqual([button["text"] for button in buttons], ["iPhone 16"])
        self.assertEqual(buttons[0]["url"], f"https://t.me/c/777/{message_id}")

    async def test_many_iphone_models_produce_only_three_ordered_buttons(self):
        items = parse_documents(["""iPhone 11 128 Black — 40000
iPhone 12 128 Black — 45000
iPhone 13 128 Black — 50000
iPhone 14 Plus 128 Black — 55000
iPhone 15 Pro Max 256 Black — 70000
iPhone 16 128 Black — 60000
iPhone 16 Plus 128 Pink — 70000
iPhone 16 Pro 256 Black — 80000
iPhone 16 Pro Max 256 Black — 90000
iPhone 17e 256 Black — 70000
iPhone 17 256 Black — 80000
iPhone 17 Pro 256 Black — 90000
iPhone 17 Pro Max 256 Black — 100000
iPhone Air 256 Black — 85000
Mac mini M4 16/256 Silver — 68800
Samsung S26 12/256 Black — 65000"""]).items
        pages = render_blocks(items, Settings())
        await self.publisher.publish(pages)
        buttons = [button for row in self.catalog_edit()["reply_markup"]["inline_keyboard"] for button in row]
        labels = [button["text"] for button in buttons]
        expected = expected_catalog_titles(pages)
        self.assertEqual(labels, expected)

    async def test_closed_catalog_keeps_buttons_and_removes_prices(self):
        await self.publisher.publish(self.pages())
        await self.publisher.hide_existing()
        entries = self.state.get("published")["messages"].values()
        for entry in entries:
            self.assertIn("Продажи закрыты", entry["content"])
            self.assertNotIn("60 000", entry["content"])
        self.assertEqual(len(self.state.get("catalog")["messages"]), 1)

    async def test_edit_failure_is_retried_without_sending_duplicates(self):
        await self.publisher.publish(self.pages())
        real = self.publisher.api
        failed = False
        async def error(method, **kwargs):
            nonlocal failed
            if method == "editMessageText" and not failed:
                failed = True
                raise RuntimeError("Temporary failure")
            return await real(method, **kwargs)
        self.publisher.api = error
        with self.assertRaises(RuntimeError):
            await self.publisher.publish(self.pages(["Dyson"]))
        self.publisher.calls.clear()
        await self.publisher.publish(self.pages(["Dyson"]))
        self.assertEqual(len(self.state.get("published")["messages"]), len(self.pages(["Dyson"])))


class CatalogControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(Path(self.temp.name) / "state.json")
        self.options = {}
        def set_option(key, value):
            self.options[key] = value
        self.service = SimpleNamespace(
            cached_items=lambda **kw: parse_documents(["iPhone 17 256 Black — 60000\nDyson HS08 — 40000"]).items,
            options=lambda: self.options, state=self.state, set_option=set_option, settings=Settings(),
            refresh_format=AsyncMock(return_value=(2, 2)))
        self.controller = CatalogController("TOKEN", self.service, [42])
        self.controller.send = AsyncMock()
        self.controller.answer_callback = AsyncMock()

    async def asyncTearDown(self):
        if self.controller.task:
            await self.controller.task
        self.temp.cleanup()

    def callback(self, data, user=42, kind="private"):
        return {"id": "callback", "data": data, "from": {"id": user},
                "message": {"chat": {"id": user, "type": kind}}}

    async def test_order_moves_selected_physical_message_by_typed_number(self):
        await self.controller.handle_callback(self.callback("order:show:0"))
        order = self.controller._draft_order(42)
        self.assertIn("Dyson", order)
        dyson = next(name for name in order if name == "Dyson")
        await self.controller.handle_callback(self.callback(f"order:select:{block_id(dyson)}"))
        await self.controller.handle_message({"text": "1", "from": {"id": 42}, "chat": {"id": 42, "type": "private"}})
        await self.controller.task
        self.assertEqual(self.options["physical_order"][0], "Dyson")
        self.assertEqual(self.options["block_order"], [])
        self.service.refresh_format.assert_awaited_once()

    async def test_order_screen_uses_current_physical_message_titles(self):
        items = parse_documents([
            "iPhone 17 256 Black — 60000\n"
            "Mac Mini (MU9D3) M4/16/256 Silver — 68500\n"
            "Apple TV 4K 128GB — 15000\n"
            "Dyson HS08 — 40000"
        ]).items
        self.service.cached_items = lambda **kw: items
        await self.controller.show_order(42, 42, 0)
        text = self.controller.send.await_args.args[1]
        keyboard = self.controller.send.await_args.args[2]["inline_keyboard"]
        labels = [button["text"] for row in keyboard for button in row]
        joined = " ".join(labels)
        self.assertIn("iPhone", joined)
        self.assertIn("Apple", joined)
        self.assertIn("Dyson", joined)
        self.assertNotIn("Mac mini", joined)
        self.assertNotIn("Apple TV", joined)
        self.assertIn("реальные сообщения", text)

    async def test_new_generation_is_prepended_without_changing_saved_order(self):
        self.options["physical_order"] = ["Dyson", "iPhone 17", "Apple"]
        items = parse_documents([
            "iPhone 17 256 Black — 60000\n"
            "Dyson HS08 — 40000\n"
            "iPhone 18 256 Blue — 150000"
        ]).items
        self.service.cached_items = lambda **kw: items
        order = self.controller._draft_order(42)
        self.assertEqual(order, ["iPhone 18", "Dyson", "iPhone 17"])

    async def test_old_control_screen_uses_latest_saved_order(self):
        self.options["physical_order"] = ["Dyson", "iPhone 17"]
        self.controller._draft_order(42)
        self.options["physical_order"] = ["iPhone 17", "Dyson"]
        self.assertEqual(self.controller._draft_order(42), ["iPhone 17", "Dyson"])

    async def test_duplicate_page_keeps_its_identity_after_moving(self):
        items = parse_documents(["\n".join(
            f"AirPods Pro 3 Color{i:03d} — {20000 + i}" for i in range(110)
        )]).items
        self.service.cached_items = lambda **kw: items
        before = self.controller.known_blocks()
        self.assertIn("Apple · 2", before)
        self.options["physical_order"] = ["Apple · 2", "Apple", *before[2:]]
        self.assertEqual(self.controller.known_blocks()[:2], ["Apple · 2", "Apple"])
        self.assertEqual(self.controller._draft_order(42)[:2], ["Apple · 2", "Apple"])

    async def test_temporarily_missing_block_keeps_saved_position(self):
        self.options["physical_order"] = ["Dyson", "Apple", "iPhone 17", "Samsung"]
        items = parse_documents([
            "iPhone 17 256 Black — 60000\n"
            "Dyson HS08 — 40000"
        ]).items
        self.service.cached_items = lambda **kw: items
        self.controller.order_selected[42] = "iPhone 17"
        order, selected = self.controller._move_selected_to(42, 1)
        self.assertEqual(selected, "iPhone 17")
        persistent = self.controller._persistent_order(order)
        self.assertEqual(persistent, ["iPhone 17", "Apple", "Dyson", "Samsung"])

    async def test_order_screen_uses_stable_iphone_generation_name(self):
        items = parse_documents([
            "iPhone 18 256 Blue — 150000\n"
            "iPhone 18 Pro 256 Orange — 180000\n"
            "Dyson HS08 — 40000"
        ]).items
        self.service.cached_items = lambda **kw: items
        known = self.controller.known_blocks()
        self.assertIn("iPhone 18", known)
        self.assertNotIn("iPhone 18 / 18 Pro", known)

    async def test_split_17_pro_max_is_a_real_movable_physical_block(self):
        source = "\n".join([
            *[f"iPhone 17 256 Base{i:02d} — {80000 + i}" for i in range(5)],
            *[f"iPhone 17 Pro Max 256 Max{i:03d} — {120000 + i}" for i in range(120)],
        ])
        items = parse_documents([source]).items
        self.service.cached_items = lambda **kw: items

        known = self.controller.known_blocks()
        self.assertIn("iPhone 17", known)
        self.assertIn("iPhone 17 Pro Max", known)

        self.controller.order_selected[42] = "iPhone 17 Pro Max"
        order, selected = self.controller._move_selected_to(42, 1)
        self.assertEqual(selected, "iPhone 17 Pro Max")
        saved = self.controller._persistent_order(order)
        self.options["physical_order"] = saved

        pages = render_blocks(items, Settings(), self.options)
        labels = physical_message_labels(list(pages.values()))
        self.assertEqual(labels[0], "iPhone 17 Pro Max")
        self.assertIn("iPhone 17", labels)

    async def test_unknown_user_and_group_cannot_change_order_or_selection(self):
        for callback in [self.callback("catalog:all", user=99), self.callback("order:apply", kind="supergroup")]:
            await self.controller.handle_callback(callback)
        self.assertEqual(self.options, {})
        self.assertIsNone(self.state.get("options"))
        self.service.refresh_format.assert_not_awaited()
