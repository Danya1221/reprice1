"""Regression coverage for the supplier rows reported under «Товары»."""
import unittest
from collections import Counter

from config import Settings
from prices import Item, activation_state, display_title, parse_documents, render_blocks, select_items
from runtime import merge_lowest


SAMPLE = """Meta Oakley HSTN S51 (F Black, L Clear) 00W8002🇺🇸 — 30 300
Meta Oakley HSTN S51 (F Black, L Prizm Black Polarized) 00W8002🇺🇸 — 32 600
Meta Oakley HSTN S51 (F Warm Grey, L Prizm Ruby) 00W8002🇺🇸 — 30 300
16Е 128 Black 🇺🇸 — 43 800
Gadgess Premium Corning Glass - 17 — 470
Gadgess Premium Corning Glass - 17 Pro — 480
Gadgess Premium Corning Glass - 17 Pro Max — 480
Gadgess Premium Corning Glass - Air — 470
Hero 12 Black🇪🇺 — 22 300
Hero 13 Black🇪🇺 — 27 500
Instax mini 13 Candy Pink — 9 800
Instax mini 13 Candy Pink 🇨🇳 — 9 300
Instax mini 13 Dreamy Blue — 9 800
Instax mini 13 Dreamy Blue 🇨🇳 — 9 300
Instax mini 13 Dreamy Purple — 9 800
Instax mini 13 Dreamy Purple 🇨🇳 — 9 300
Instax mini 13 Dreamy White — 9 800
Instax mini 13 Dreamy White 🇨🇳 — 9 300
Instax mini 13 Lagoon Green — 9 800
Instax mini 13 Lagoon Green 🇨🇳 — 9 300
Magic Mouse 3 USB-C (White) 🖱️ — 6 200
Plaud Note Pro Black — 16 300
Plaud Note Pro Silver — 16 300
Sennheiser HD620S Black🇪🇺 — 22 100
X8 Pro Max. 12/256 Blue 🇪🇺 — 40 800
Яндекс Стрит Зеленая Алиса — 8 500
Яндекс Стрит Зеленая Алиса 🇷🇺 — 8 000
Яндекс Стрит Оранжевая Алиса — 8 500
Яндекс Стрит Оранжевая Алиса 🇷🇺 — 8 000"""

EXPECTED_BLOCKS = (
    ["Oakley Meta"] * 3 + ["iPhone 16e"] + ["Аксессуары"] * 4
    + ["GoPro"] * 2 + ["Kodak / Fujifilm"] * 10 + ["Apple Accessories"]
    + ["PLAUD"] * 2 + ["Sennheiser", "POCO"] + ["Яндекс"] * 4
)


class SupplierCategoryTests(unittest.TestCase):
    def test_legion_and_moto_do_not_inherit_the_audio_supplier_header(self):
        examples = (("Legion Y70 12/256 Black", "Lenovo"),
                    ("Moto Edge 70 (X70 Air) 12/256 Black", "Motorola"))
        for title, brand in examples:
            with self.subTest(title=title):
                fresh = parse_documents(["Bowers & Wilkins\n" + title + " — 40000"]).items[0]
                cached = Item.from_dict({**fresh.to_dict(), "block": "Bowers & Wilkins",
                                         "title": "Bowers & Wilkins " + title})
                self.assertEqual(fresh.block, brand)
                self.assertEqual(cached.block, brand)
                self.assertEqual(cached.title, fresh.title)
                self.assertTrue(fresh.title.startswith(brand))

    def test_samsung_a_shorthand_and_other_reported_rows_leave_uncategorized_goods(self):
        examples = (
            ("A36 8/256 Lavender 🇦🇪", "Samsung A + S25", "Samsung A36"),
            ("A07s 4/128 Black 🇷🇺", "Samsung A + S25", "Samsung A07s"),
            ("A18 6/128 Silver 🇰🇿", "Samsung A + S25", "Samsung A18"),
            ("A36 5G 8GB/256GB Lime 🇦🇪", "Samsung A + S25", "Samsung A36"),
            ('Acer Nitro ANV15-52 15.6" Core 5 210H/RTX 4050/16GB/SSD 512', "Acer", "Acer Nitro"),
            ("Монитор 27'' Nitro VG270UX1bmi, 2560x1440, IPS, 200Hz", "Acer", "Nitro VG270"),
            ("5 Slim Digital 825GB (2116В) 🇬🇧", "PlayStation", "PlayStation 5 Slim Digital"),
            ("GTA 6 🇦🇪", "Игры", "GTA 6"),
            ("🔌HOCO QC3.0+TypeC 20W C97A White", "Аксессуары", "HOCO QC3.0"),
        )
        for title, block, description in examples:
            with self.subTest(title=title):
                result = parse_documents(["Xiaomi\n" + title + " — 27100"])
                fresh = result.items[0]
                cached = Item.from_dict({**fresh.to_dict(), "title": title, "block": "Товары"})
                for item in (fresh, cached):
                    self.assertEqual(item.block, block)
                    self.assertIn(description, display_title(item))

    def test_device_bundle_details_do_not_put_complete_devices_in_accessories(self):
        examples = (
            ("15R 12/256 CPH2769 Mint (No Charger) 🇪🇺", "OnePlus", "Mint Breeze без зарядки"),
            ("Honor 400 8/256 Midnight Blackбез зарядки 🇪🇺", "Honor", "Black без зарядки"),
            ("MatePad Pro 12.2 12+256GB PaperMatte WF+Чехол Gray 53014SVK 🇷🇺", "Huawei", "Wi-Fi Gray 53014SVK с чехлом"),
            ("Mi 14T Pro 12/512 Titan Blueбез зарядки 🇪🇺", "Xiaomi", "Blue без зарядки"),
            ("Redmi Pad 2 4/256 Wi-Fi 11 Purple (чехол в комплекте) 🇪🇺", "Redmi", "Lavender Purple с чехлом"),
            ("⌚️ Google Pixel Watch 5 Wi-Fi 45mm Matte Black Aluminum Case/Obsidian Active Band", "Google", "Aluminum Case/Obsidian Active Band"),
            ("OnePlus 13R Original Sandstone Magnetic Case Black", "Аксессуары", "Magnetic Case"),
            ("OnePlus 15 sandstone Black case 🇪🇺", "Аксессуары", "Black case"),
            ("Pad 4 Folio Case Brown 🇪🇺", "Аксессуары", "Folio Case"),
            ("Pencil Pro MX2D3", "Аксессуары", "Pencil Pro"),
            ("🔌Google Charger 45W USB-C White", "Аксессуары", "Google Charger"),
            ("Lightning Digital AV Adapter MD826", "Аксессуары", "Digital AV Adapter"),
        )
        for title, block, description in examples:
            with self.subTest(title=title):
                fresh = parse_documents(["Аксессуары\n" + title + " — 35000"]).items[0]
                cached = Item.from_dict({**fresh.to_dict(), "title": title, "block": "Аксессуары", "accessory": True})
                for item in (fresh, cached):
                    self.assertEqual((item.block, item.accessory), (block, block == "Аксессуары"))
                    self.assertIn(description, display_title(item))
                    self.assertFalse(item.title.startswith("\ufe0f"))

    def test_supplier_spellings_merge_without_merging_different_bundles(self):
        first = parse_documents(['''15R 12/256 CPH2769 Mint (No Charger) 🇪🇺 — 47 800
Redmi Pad 2 11" 4/256 Wi-Fi Lavender Purple с чехлом 🇪🇺 — 18 500
Redmi Pad 2 11" 4/256 Wi-Fi Lavender Purple 🇪🇺 — 17 700''']).items
        second = parse_documents(['''OnePlus 15R 12/256 CPH2769 Mint Breezeбез зарядки 🇪🇺 — 48 000
Redmi Pad 2 4/256 Wi-Fi 11 Purple (чехол в комплекте) 🇪🇺 — 18 400''']).items
        merged = merge_lowest([first, second])
        self.assertEqual({str(item.price) for item in merged}, {"47800", "18400", "17700"})

    def test_dji_microphone_kit_is_visible_with_accessories_disabled(self):
        title = "DJI Mic Mini (2TX+1RX+Charging Case)"
        fresh = parse_documents([title + " — 6 900"]).items[0]
        cached = Item.from_dict({**fresh.to_dict(), "block": "Аксессуары", "accessory": True})
        for item in (fresh, cached):
            with self.subTest(item=item):
                self.assertEqual((item.title, item.block, item.accessory),
                                 (title, "DJI / Insta360", False))
                self.assertEqual(str(item.price), "6900")
                self.assertEqual(select_items([item], Settings(allow_accessories=False)), [item])

    def test_separately_sold_microphone_cases_remain_accessories(self):
        for title in (
            "DJI Mic Mini Charging Case",
            "Charging Case for DJI Mic Mini",
            "DJI Mic Mini (Charging Case)",
            "DJI Mic Mini Case (2TX+1RX)",
            "Чехол DJI Mic Mini (2TX+1RX+Charging Case)",
        ):
            with self.subTest(title=title):
                fresh = parse_documents([title + " — 2000"]).items[0]
                cached = Item.from_dict(fresh.to_dict())
                for item in (fresh, cached):
                    self.assertEqual((item.block, item.accessory), ("Аксессуары", True))
                    self.assertEqual(select_items([item], Settings(allow_accessories=False)), [])

    def test_pixel_watch_case_and_active_band_are_device_descriptions(self):
        sample = """Google Pixel Watch 5 WI-FI 41mm Matte Black Aluminum Case / Obsidian Active Band (2nd gen)🇺🇸 — 33 100
Google Pixel Watch 5 WI-FI 41mm Polished Silver Aluminum Case / Fog Active Band (2nd gen)🇺🇸 — 33 100
Google Pixel Watch 5 WI-FI 41mm Satin Pyrite Aluminum Case / Olive Active Band (2nd gen)🇺🇸 — 33 100
Google Pixel Watch 5 WI-FI 45mm Black Aluminum Case / Obsidian Active Band (2nd gen)🇺🇸 — 34 600
Google Pixel Watch 5 WI-FI 45mm Polished Silver Case / Fog Active Band🇺🇸 — 34 600
Google Pixel Watch 5 WI-FI 45mm Satin Pyrite Aluminum Case / Olive Active Band (2nd gen)🇺🇸 — 34 600"""
        fresh = parse_documents([sample]).items
        cached = [Item.from_dict({**item.to_dict(), "block": "Аксессуары", "accessory": True}) for item in fresh]
        for items in (fresh, cached):
            self.assertEqual(len(items), 6)
            for item in items:
                self.assertEqual((item.block, item.accessory), ("Google", False))
                self.assertEqual(activation_state(item.title), "unknown")
            selected = select_items(items, Settings(allow_accessories=False))
            self.assertEqual(len(selected), 6)
            self.assertEqual([str(item.price) for item in selected], ["33100"] * 3 + ["34600"] * 3)
            text = "\n".join(render_blocks(selected, Settings()).values())
            self.assertNotIn("<b>— Актив —</b>", text)
            self.assertEqual(text.count("Active Band"), 6)

    def test_explicit_activation_markers_still_win_over_band_description(self):
        title = "Google Pixel Watch 5 WI-FI 41mm Aluminum Case / Obsidian Active Band"
        for marker in ("Актив", "Active", "Activated", "Pre-activated"):
            with self.subTest(marker=marker):
                self.assertEqual(activation_state(title + " · " + marker), "active")
        for marker in ("Не актив", "Не активирован", "Inactive", "Not activated"):
            with self.subTest(marker=marker):
                self.assertEqual(activation_state(title + " · " + marker), "inactive")
        accessory = parse_documents(["Чехол для Google Pixel Watch 5 41mm Aluminum Case — 2000"]).items[0]
        self.assertTrue(accessory.accessory)

    def test_all_reported_rows_get_categories_without_price_or_country_loss(self):
        result = parse_documents(["Товары\n" + SAMPLE])
        self.assertFalse(result.rejected)
        self.assertEqual(len(result.items), 29)
        self.assertEqual([item.block for item in result.items], EXPECTED_BLOCKS)
        self.assertEqual(result.items[3].title, "iPhone 16e 128 Black 🇺🇸")
        self.assertEqual([str(item.price) for item in result.items[:10]],
                         ["30300", "32600", "30300", "43800", "470", "480", "480", "470", "22300", "27500"])
        instax = [item for item in result.items if item.block == "Kodak / Fujifilm"]
        self.assertEqual(Counter(("🇨🇳" in item.title, str(item.price)) for item in instax),
                         {(False, "9800"): 5, (True, "9300"): 5})
        self.assertTrue(all(not item.accessory for item in result.items if item.block == "Oakley Meta"))
        self.assertEqual([item.accessory for item in result.items[4:8]], [True] * 4)
        self.assertFalse(result.items[20].accessory)

        pages = render_blocks(result.items, Settings())
        self.assertEqual(sum(page.count("<code>") for page in pages.values()), 29)
        self.assertNotIn("Товары", "\n".join(pages.values()))
        self.assertIn("<b>— Apple Accessories —</b>", "\n".join(pages.values()))

    def test_already_cached_goods_are_reclassified_without_refetch(self):
        fresh = parse_documents([SAMPLE]).items
        cached = []
        for row, item in zip(SAMPLE.splitlines(), fresh):
            value = item.to_dict()
            value.update(title=row.rsplit(" — ", 1)[0], block="Товары", accessory=False)
            cached.append(Item.from_dict(value))
        self.assertEqual([item.block for item in cached], EXPECTED_BLOCKS)
        self.assertEqual([item.key for item in cached], [item.key for item in fresh])
        self.assertEqual([item.accessory for item in cached], [item.accessory for item in fresh])

    def test_screen_protectors_obey_accessory_filter_in_fresh_and_cached_prices(self):
        fresh = parse_documents([SAMPLE]).items
        cached = [Item.from_dict(item.to_dict()) for item in fresh]
        for items in (fresh, cached):
            selected = select_items(items, Settings(allow_accessories=False))
            self.assertEqual(len(selected), 25)
            self.assertFalse(any("Gadgess" in item.title for item in selected))
            self.assertTrue(any("Magic Mouse" in item.title for item in selected))
            self.assertEqual(len(select_items(items, Settings(), {"allow_accessories": True})), 29)

    def test_known_rows_do_not_inherit_previous_supplier_section(self):
        result = parse_documents(["Samsung\nS26 12/256 Black — 65000\n" + SAMPLE])
        self.assertEqual([item.block for item in result.items[1:]], EXPECTED_BLOCKS)
        self.assertFalse(any(item.title.startswith("Samsung ") for item in result.items[1:]))

    def test_nearby_names_are_not_assigned_to_unrelated_brands(self):
        rows = [
            ("Meta Quest 3 512GB White — 40000", "Meta Quest", False),
            ("Honor X8 8/128 Black — 20000", "Honor", False),
            ("X8 12/256 Blue — 20000", "Товары", False),
            ("Hero Stand Black — 2000", "Товары", False),
            ("Oakley Meta HSTN Clear Glasses — 30000", "Oakley Meta", False),
            ("PLAUD Note Pro Black — 16000", "PLAUD", False),
        ]
        for row, block, accessory in rows:
            with self.subTest(row=row):
                item = parse_documents([row]).items[0]
                self.assertEqual((item.block, item.accessory), (block, accessory))

    def test_iphone_e_variants_share_one_canonical_name(self):
        for model in ("16Е", "16е", "16E", "16e", "16 Е", "iPhone 16Е", "Айфон 16Е"):
            with self.subTest(model=model):
                item = parse_documents([f"{model} 128 Black 🇺🇸 — 43800"]).items[0]
                self.assertEqual(item.title, "iPhone 16e 128 Black 🇺🇸")
                self.assertEqual(item.block, "iPhone 16e")


if __name__ == "__main__":
    unittest.main()
