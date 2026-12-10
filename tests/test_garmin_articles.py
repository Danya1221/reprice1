import unittest
from decimal import Decimal

from config import Settings
from prices import Item, parse_documents, render_blocks
from runtime import merge_lowest
from supplier import table_text


class GarminArticleTest(unittest.TestCase):
    def test_article_rows_are_not_products_and_names_keep_prices(self):
        text = '''Fenix 9 pro
▫️ Garmin Fenix 9 Pro 51mm balck inReach — 113 000 ₽
      арт. 010-04337-11
▫️ Garmin Fenix 9 Pro 51 mm Titanium grey — 102 000 ₽
      арт. 010-04337-26
▫️ Garmin Fenix 9 Pro 51 mm Black — 107 000 ₽
      арт. 010-04337-16
▫️ Garmin Fenix 9 Pro 47 mm Black inReach — 99 000 ₽
      арт. 010-04336-11
▫️ Garmin Fenix 9 Pro 47 mm Titanium grey — 95 000 ₽
      арт. 010-04336-26
▫️ Garmin Fenix 9 Pro 47 mm Titanium grey inReach — 99 000 ₽
      арт. 010-04336-21
▫️ Garmin Fenix 9 Pro 43 mm Shell Pink/Autumn Orange inReach — 92 000 ₽
      арт. 010-04335-01'''
        items = parse_documents([text]).items
        self.assertEqual(len(items), 7)
        self.assertEqual([item.price for item in items], list(map(Decimal, ['113000', '102000', '107000', '99000', '95000', '99000', '92000'])))
        self.assertTrue(all(item.title.startswith('Garmin Fenix 9 Pro') and item.block == 'Garmin' for item in items))
        output = '\n'.join(render_blocks(items, Settings()).values())
        self.assertIn('Garmin Fenix 9 Pro 51 mm Black inReach (арт. 010-04337-11) — 113 000', output)
        self.assertIn('Garmin Fenix 9 Pro 43 mm Shell Pink/Autumn Orange inReach (арт. 010-04335-01)', output)
        self.assertEqual(output.count('(арт. 010-'), 7)

    def test_article_between_name_and_price_does_not_break_join(self):
        result = parse_documents(['Garmin Fenix 9 Pro 47mm Black\nарт. 010-04336-11\n99 000 ₽'])
        self.assertEqual([(item.title, item.price) for item in result.items],
                         [('Garmin Fenix 9 Pro 47mm Black (арт. 010-04336-11)', Decimal('99000'))])

    def test_sku_column_and_suffix_survive_storage_and_rendering(self):
        table = table_text([
            ["Модель", "Артикул", "Цена"],
            ["Garmin Fenix 9 Pro Solar 47mm inReach 🇪🇺", "010-04338-01", "95 500"],
            ["Dyson HS08", "010-04338-01", "40 000"],
        ])
        rows = parse_documents([table, "Forerunner 165 Music Turquoise/Aqua\n23 500 ₽\nарт. 010-02863-32"]).items
        rows = [Item.from_dict(item.to_dict()) for item in rows]
        pages = render_blocks(rows, Settings(), model_catalog=True)
        output = "\n".join(pages.values())
        self.assertIn("Garmin Fenix 9 Pro Solar 47 mm inReach (арт. 010-04338-01) 🇪🇺 — 95 500", output)
        self.assertIn("Garmin Forerunner 165 Music Turquoise/Aqua (арт. 010-02863-32) — 23 500", output)
        self.assertIn("Dyson HS08 — 40 000", output)
        self.assertEqual(output.count("010-04338-01"), 1)

    def test_incomplete_or_conflicting_variants_do_not_inherit_the_wrong_article(self):
        confirmed = parse_documents(["Garmin Fenix 9 Pro 47 mm Carbon DLC Black inReach (арт. 010-04336-11) 🇪🇺 — 99 000"]).items
        plain = parse_documents(["Garmin Fenix 9 Pro 47mm Carbon DLC Black inReach 🇪🇺 — 93 500"]).items
        other = parse_documents(["Garmin Fenix 9 Pro 47 mm Carbon DLC Black — 86 500"]).items
        merged = merge_lowest([confirmed, plain, other])
        output = "\n".join(render_blocks(merged, Settings()).values())
        self.assertEqual(len(merged), 2)
        self.assertIn("010-04336-11) 🇪🇺 — 93 500", output)
        self.assertIn("Black (арт. уточняется) — 86 500", output)
        conflicting = parse_documents(["Garmin Fenix 9 Pro 47 mm Carbon DLC Black inReach арт. 010-04336-10 🇪🇺 — 94 000"]).items
        self.assertEqual(len(merge_lowest([confirmed, conflicting, plain])), 3)
