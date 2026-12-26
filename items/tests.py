import shutil
import subprocess
from datetime import datetime
from datetime import timezone as datetime_timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib import admin
from django.contrib.auth.models import AnonymousUser
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template.loader import get_template, render_to_string
from django.test import RequestFactory, TestCase
from django.utils import timezone
from PIL import Image

from printer.latex import generate_pdf
from printer.models import Printer

from . import admin as items_admin
from .admin import ItemAdmin
from .bar_menu import (
    MENU_CATEGORY_CHOICES,
    BarMenuContext,
    BarMenuOptionsForm,
    build_bar_menu,
    prepare_bar_menu_images,
)
from .models import (
    BeerType,
    Fridge,
    FridgeShelfAssignment,
    InventoryEntry,
    InventorySnapshot,
    Item,
    Shelf,
    ShelfItem,
)


class ItemModelTest(TestCase):
    def test_purchase_prices_are_calculated_from_excluding_vat_price(self):
        item = Item(
            purchasePriceInDKKExcludingVAT=Decimal("10.00"),
            priceInDKK=Decimal("25.00"),
        )

        self.assertEqual(item.purchasePriceInDKK, Decimal("12.50"))
        self.assertEqual(item.priceInDKKExcludingVAT, Decimal("20.00"))

    def test_suggested_selling_price_is_rounded_up_to_five_dkk(self):
        item = Item(
            purchasePriceInDKKExcludingVAT=Decimal("10.00"),
            priceInDKK=Decimal("25.00"),
        )

        self.assertEqual(item.suggestedSellingPriceInDKK, Decimal("20.00"))

    def test_price_properties_return_none_without_purchase_price(self):
        item = Item(priceInDKK=Decimal("25.00"))

        self.assertIsNone(item.purchasePriceInDKK)
        self.assertIsNone(item.suggestedSellingPriceInDKK)
        self.assertIsNone(item.actualProfit)

    def test_actual_profit_and_margin_are_calculated(self):
        item = Item(
            purchasePriceInDKKExcludingVAT=Decimal("10.00"),
            priceInDKK=Decimal("25.00"),
        )

        self.assertEqual(item.actualProfit, Decimal("10.00"))
        self.assertEqual(item.profitMargin, Decimal("50.00"))

    def test_computed_price_properties_are_limited_to_two_decimal_places(self):
        item = Item(
            purchasePriceInDKKExcludingVAT=Decimal("10.01"),
            priceInDKK=Decimal("25.01"),
        )

        self.assertEqual(item.purchasePriceInDKK, Decimal("12.51"))
        self.assertEqual(item.priceInDKKExcludingVAT, Decimal("20.01"))
        self.assertEqual(item.actualProfit, Decimal("10.00"))
        self.assertEqual(item.profitMargin, Decimal("49.98"))

    def test_profit_margin_is_full_when_purchase_price_is_zero(self):
        item = Item(
            purchasePriceInDKKExcludingVAT=Decimal("0.00"),
            priceInDKK=Decimal("25.00"),
        )

        self.assertEqual(item.actualProfit, Decimal("20.00"))
        self.assertEqual(item.profitMargin, Decimal("100.00"))

    def test_profit_margin_is_none_when_selling_price_is_zero(self):
        item = Item(
            purchasePriceInDKKExcludingVAT=Decimal("10.00"),
            priceInDKK=Decimal("0.00"),
        )

        self.assertEqual(item.actualProfit, Decimal("-10.00"))
        self.assertIsNone(item.profitMargin)

    def test_profit_margin_is_negative_when_selling_at_a_loss(self):
        item = Item(
            purchasePriceInDKKExcludingVAT=Decimal("25.00"),
            priceInDKK=Decimal("25.00"),
        )

        self.assertEqual(item.actualProfit, Decimal("-5.00"))
        self.assertEqual(item.profitMargin, Decimal("-25.00"))

    def test_current_amount_uses_the_latest_inventory_snapshot(self):
        item = Item.objects.create(name="Test item", priceInDKK=Decimal("25.00"))
        older_snapshot = InventorySnapshot.objects.create(
            datetime=datetime(2026, 1, 1, tzinfo=datetime_timezone.utc)
        )
        latest_snapshot = InventorySnapshot.objects.create(
            datetime=datetime(2026, 1, 2, tzinfo=datetime_timezone.utc)
        )
        InventoryEntry.objects.create(item=item, snapshot=older_snapshot, amount=2)
        InventoryEntry.objects.create(item=item, snapshot=latest_snapshot, amount=7)

        self.assertEqual(item.current_amount, 7)

    def test_current_amount_is_zero_without_inventory_entries(self):
        item = Item.objects.create(name="Test item", priceInDKK=Decimal("25.00"))

        self.assertEqual(item.current_amount, 0)

    def test_is_new_is_true_for_unpersisted_and_recent_items(self):
        now = datetime(2026, 1, 31, tzinfo=datetime_timezone.utc)

        with patch("items.models.timezone.now", return_value=now):
            self.assertTrue(Item(name="New item", priceInDKK=Decimal("25.00")).isNew)

            item = Item.objects.create(name="New item", priceInDKK=Decimal("25.00"))
            item.created = now - timezone.timedelta(days=29)
            self.assertTrue(item.isNew)

    def test_is_new_is_false_for_items_older_than_thirty_days(self):
        now = datetime(2026, 1, 31, tzinfo=datetime_timezone.utc)
        item = Item.objects.create(name="Old item", priceInDKK=Decimal("25.00"))
        item.created = now - timezone.timedelta(days=31)

        with patch("items.models.timezone.now", return_value=now):
            self.assertFalse(item.isNew)


class ItemAdminTest(TestCase):
    def test_profit_margin_column_is_orderable(self):
        item_admin = ItemAdmin(Item, admin.site)
        Item.objects.create(
            name="Low margin",
            purchasePriceInDKKExcludingVAT=Decimal("20.00"),
            priceInDKK=Decimal("25.00"),
        )
        Item.objects.create(
            name="High margin",
            purchasePriceInDKKExcludingVAT=Decimal("10.00"),
            priceInDKK=Decimal("25.00"),
        )
        Item.objects.create(name="No margin", priceInDKK=Decimal("25.00"))

        queryset = item_admin.get_queryset(None)

        self.assertEqual(ItemAdmin.profitMargin.admin_order_field, "profit_margin")
        self.assertEqual(
            list(queryset.order_by("profit_margin").values_list("name", flat=True)),
            ["No margin", "Low margin", "High margin"],
        )
        self.assertEqual(
            list(queryset.order_by("-profit_margin").values_list("name", flat=True)),
            ["High margin", "Low margin", "No margin"],
        )

    def test_item_admin_loads_dynamic_suggested_price_script(self):
        media = ItemAdmin(Item, admin.site).media

        self.assertIn("js/item_admin.js", media._js)

    def test_suggested_price_has_dynamic_update_target(self):
        item = Item(purchasePriceInDKKExcludingVAT=Decimal("10.00"))

        rendered_price = ItemAdmin(Item, admin.site).suggested_selling_price(item)

        self.assertIn('id="suggested-selling-price"', rendered_price)
        self.assertIn("20", rendered_price)

    def test_computed_readonly_fields_have_dynamic_update_targets(self):
        item = Item(
            purchasePriceInDKKExcludingVAT=Decimal("10.00"),
            priceInDKK=Decimal("25.00"),
        )
        item_admin = ItemAdmin(Item, admin.site)

        rendered_fields = {
            "purchasePriceInDKK": item_admin.purchasePriceInDKK(item),
            "priceInDKKExcludingVAT": item_admin.priceInDKKExcludingVAT(item),
            "actualProfit": item_admin.actualProfit(item),
            "profitMargin": item_admin.profitMargin(item),
        }

        expected_targets = {
            "purchasePriceInDKK": "purchase-price",
            "priceInDKKExcludingVAT": "price-excluding-vat",
            "actualProfit": "actual-profit",
            "profitMargin": "profit-margin",
        }
        for field_name, target_id in expected_targets.items():
            with self.subTest(field_name=field_name):
                self.assertIn(f'id="{target_id}"', rendered_fields[field_name])


class BarMenuTest(TestCase):
    def setUp(self):
        self.bar = Fridge.objects.create(name="BarBaren")
        self.fridge = Fridge.objects.create(name="Kæle-0", order=1)
        self.shelf = self.make_shelf("Alpha", self.fridge)
        self.bar_shelf = self.make_shelf("Fad", self.bar)
        self.ipa = BeerType.objects.create(name="IPA")
        self.sour = BeerType.objects.create(name="Sour")

    def make_shelf(self, name, fridge):
        shelf = Shelf.objects.create(name=name)
        FridgeShelfAssignment.objects.create(shelf=shelf, fridge=fridge)
        return shelf

    def item(self, name, shelf=None, type=None, order=0, **kwargs):
        item = Item.objects.create(
            name=name,
            type=type,
            priceInDKK=kwargs.pop("priceInDKK", Decimal("25.50")),
            **kwargs,
        )
        if shelf:
            ShelfItem.objects.create(item=item, shelf=shelf, order=order)
        return item

    def entries(self, menu):
        return [
            entry
            for section in menu["sections"]
            for group in section["groups"]
            for entry in group["items"]
        ]

    def test_selection_and_duplicate_locations(self):
        shared = self.item("Shared", self.shelf, self.ipa)
        ShelfItem.objects.create(item=shared, shelf=self.bar_shelf)
        self.item("Draft", self.bar_shelf, self.ipa)
        self.item("Out", self.shelf, self.ipa, inStock=False)
        self.item("Unshelved", type=self.ipa)
        orphan = Shelf.objects.create(name="Orphan")
        no_fridge = self.item("No fridge", orphan, self.ipa)

        without = self.entries(build_bar_menu(False, self.bar))
        with_bar = self.entries(build_bar_menu(True, self.bar))

        self.assertEqual(
            [entry["item"].name for entry in without], ["No fridge", "Shared"]
        )
        self.assertEqual(
            [fridge.name for fridge in without[1]["locations"]], ["Kæle-0"]
        )
        self.assertEqual(
            [entry["item"].name for entry in with_bar], ["Draft", "No fridge", "Shared"]
        )
        self.assertEqual(without[0]["item"], no_fridge)
        self.assertEqual(
            build_bar_menu(False, self.bar)["unassigned_shelves"], [orphan]
        )
        shared_entry = next(entry for entry in with_bar if entry["item"] == shared)
        self.assertEqual(
            [fridge.name for fridge in shared_entry["locations"]],
            ["BarBaren", "Kæle-0"],
        )

    def test_inference_uses_nearest_typed_item_and_warns(self):
        unknown = self.item("Mystery", self.shelf, order=0)
        anchor = self.item("Anchor", self.shelf, self.ipa, order=1)
        self.item("Sour", self.shelf, self.sour, order=3)
        menu = build_bar_menu(False, self.bar)
        entries = self.entries(menu)

        self.assertEqual(entries[0]["item"], anchor)
        self.assertEqual(entries[1]["item"], unknown)
        self.assertIn(unknown, menu["warnings"])
        self.assertEqual(menu["sections"][0]["title"], "Specialøl")

    def test_related_ipa_styles_are_grouped_together(self):
        neipa = BeerType.objects.create(name="NEIPA")
        ipa_item = self.item("IPA", self.shelf, self.ipa)
        neipa_item = self.item("NEIPA", self.shelf, neipa)
        sour_item = self.item("Sour", self.shelf, self.sour)
        beer_groups = build_bar_menu(False, self.bar)["sections"][0]["groups"]
        self.assertEqual(
            [entry["item"] for entry in beer_groups[0]["items"]], [ipa_item, neipa_item]
        )
        self.assertEqual(beer_groups[1]["items"][0]["item"], sour_item)

    def test_subgroup_sorts_by_item_name_not_type_or_inferred_neighbour(self):
        neipa = BeerType.objects.create(name="NEIPA")
        self.item("Alpha", self.shelf, order=0)
        self.item("Zulu", self.shelf, self.ipa, order=1)
        other_shelf = self.make_shelf("Other", self.fridge)
        self.item("Bravo", other_shelf, neipa)

        group = build_bar_menu(False, self.bar)["sections"][0]["groups"][0]

        self.assertEqual(group["label"], "IPA og Pale Ale")
        self.assertEqual(
            [entry["item"].name for entry in group["items"]],
            ["Alpha", "Bravo", "Zulu"],
        )

    def test_subgroup_sorts_danish_letters_after_z(self):
        for name in ("Ål", "Æble", "Zulu", "Øl", "Éclair", "banan"):
            self.item(name, self.shelf, self.ipa)

        group = build_bar_menu(False, self.bar)["sections"][0]["groups"][0]

        self.assertEqual(
            [entry["item"].name for entry in group["items"]],
            ["banan", "Éclair", "Zulu", "Æble", "Øl", "Ål"],
        )

    def test_categories_prices_alcohol_free_and_order(self):
        pilsner = BeerType.objects.create(name="Pilsner")
        rtd = BeerType.objects.create(name="RTD")
        cider = BeerType.objects.create(name="Cider")
        drinks = BeerType.objects.create(name="Mixed Drink")
        shots = BeerType.objects.create(name="Shots")
        mixed_shots = BeerType.objects.create(name="Mixed Shots")
        soda = BeerType.objects.create(name="Soda")
        alcohol_free = BeerType.objects.create(name="Non-Alcoholic")
        self.item("Standard", self.shelf, pilsner, priceInDKK=Decimal("12"))
        self.item("5 Valgfri Flaskeøl", self.shelf, pilsner, priceInDKK=Decimal("50"))
        self.item("Special", self.shelf, self.ipa, priceInDKK=Decimal("30"))
        self.item("Alcohol-free IPA", self.shelf, self.ipa, nonAlcoholic=True)
        self.item(
            "Alcohol-free beer", self.shelf, alcohol_free, priceInDKK=Decimal("12")
        )
        self.item("5 Valgfri RTD", self.shelf, rtd, priceInDKK=Decimal("80"))
        self.item("Cider", self.shelf, cider)
        self.item("Drink", self.shelf, drinks)
        self.item("Shot", self.shelf, shots)
        self.item("Mixed shot", self.shelf, mixed_shots)
        self.item("Soda", self.shelf, soda, priceInDKK=Decimal("12"), nonAlcoholic=True)

        menu = build_bar_menu(False, self.bar)
        self.assertEqual(
            [section["title"] for section in menu["sections"]],
            [
                "Almindelige flaskeøl",
                "Specialøl",
                "Alkoholfri øl",
                "RTD og cider",
                "Drinks",
                "Shots",
                "Sodavand og andet",
            ],
        )
        by_section = {
            section["title"]: {
                entry["item"].name
                for group in section["groups"]
                for entry in group["items"]
            }
            for section in menu["sections"]
        }
        self.assertEqual(
            by_section["Almindelige flaskeøl"], {"Standard", "5 Valgfri Flaskeøl"}
        )
        self.assertEqual(
            by_section["Alkoholfri øl"], {"Alcohol-free IPA", "Alcohol-free beer"}
        )
        self.assertEqual(by_section["RTD og cider"], {"5 Valgfri RTD", "Cider"})
        self.assertEqual(by_section["Drinks"], {"Drink", "Mixed shot"})
        self.assertEqual(by_section["Shots"], {"Shot"})
        self.assertEqual(by_section["Sodavand og andet"], {"Soda"})

        rtd_cider = next(
            section
            for section in menu["sections"]
            if section["title"] == "RTD og cider"
        )
        self.assertEqual(
            [group["label"] for group in rtd_cider["groups"]],
            ["Ready-to-drink", "Cider"],
        )
        drinks_section = next(
            section for section in menu["sections"] if section["title"] == "Drinks"
        )
        self.assertEqual(
            [group["label"] for group in drinks_section["groups"]],
            ["Drinks", "Mixed Shots"],
        )

        selected = build_bar_menu(False, self.bar, categories=["shots", "rtd_cider"])
        self.assertEqual(
            [section["title"] for section in selected["sections"]],
            ["RTD og cider", "Shots"],
        )
        self.assertEqual(
            {entry["item"].name for entry in self.entries(selected)},
            {"5 Valgfri RTD", "Cider", "Shot"},
        )

        source = render_to_string("barmenu/barmenu.tex", menu)
        for section in menu["sections"]:
            for group in section["groups"]:
                if group["label"]:
                    self.assertIn(group["label"], source)

    def test_alcohol_free_beers_share_one_alphabetical_section_without_subheading(self):
        alcohol_free = BeerType.objects.create(name="Non-Alcoholic")
        self.item("Zulu IPA", self.shelf, self.ipa, nonAlcoholic=True)
        self.item("Bravo Sour", self.shelf, self.sour, nonAlcoholic=True)
        self.item("Alpha Beer", self.shelf, alcohol_free)

        menu = build_bar_menu(False, self.bar)
        section = menu["sections"][0]

        self.assertEqual(section["title"], "Alkoholfri øl")
        self.assertEqual(len(section["groups"]), 1)
        self.assertIsNone(section["groups"][0]["label"])
        self.assertEqual(
            [entry["item"].name for entry in section["groups"][0]["items"]],
            ["Alpha Beer", "Bravo Sour", "Zulu IPA"],
        )
        source = render_to_string("barmenu/barmenu.tex", menu)
        self.assertEqual(source.count(r"\bfseries\color{fcblue} Alkoholfri øl"), 1)
        self.assertNotIn(r"\color{fcblue}\bfseries IPA og Pale Ale}", source)
        self.assertNotIn(r"\color{fcblue}\bfseries Sour}", source)

    def test_untyped_non_alcoholic_beer_uses_neighbour_for_section(self):
        unknown = self.item("Mystery", self.shelf, order=0, nonAlcoholic=True)
        self.item("IPA", self.shelf, self.ipa, order=1)
        menu = build_bar_menu(False, self.bar)
        alcohol_free = next(
            section
            for section in menu["sections"]
            if section["title"] == "Alkoholfri øl"
        )
        self.assertIsNone(alcohol_free["groups"][0]["label"])
        self.assertEqual(alcohol_free["groups"][0]["items"][0]["item"], unknown)
        self.assertIn(unknown, menu["warnings"])

    def test_ambiguous_shelves_and_unmapped_types_are_not_guessed(self):
        self.item("IPA", self.shelf, self.ipa, order=0)
        unknown = self.item("Mystery", self.shelf, order=1)
        self.item("Sour", self.shelf, self.sour, order=2)
        unmapped = self.item(
            "Unknown type",
            self.shelf,
            BeerType.objects.create(name="Future style"),
            order=3,
        )
        menu = build_bar_menu(False, self.bar)
        other = menu["sections"][-1]

        self.assertEqual(other["title"], "Andet")
        self.assertEqual(
            {entry["item"] for group in other["groups"] for entry in group["items"]},
            {unknown, unmapped},
        )
        self.assertEqual(set(menu["warnings"]), {unknown, unmapped})

    def test_additional_beer_styles_use_their_menu_groups(self):
        examples = {
            "Czech Pilsner": "Pilsner / Blonde",
            "Helles": "Lager",
            "Doppelbock": "Bock",
            "Double IPA": "IPA og Pale Ale",
            "New England IPA": "IPA og Pale Ale",
            "Pale Ale": "IPA og Pale Ale",
            "Brown Ale": "Ale",
            "Tripel": "Belgisk øl",
            "Hefeweizen": "Hvedeøl",
            "Berliner Weisse": "Sour",
            "Imperial Stout": "Stout / porter",
        }
        for type_name in examples:
            self.item(type_name, self.shelf, BeerType.objects.create(name=type_name))
        regular = self.item(
            "Regular lager",
            self.shelf,
            BeerType.objects.get(name="Helles"),
            priceInDKK=Decimal("12"),
        )
        alcohol_free = self.item(
            "Alcohol-free wheat",
            self.shelf,
            BeerType.objects.get(name="Hefeweizen"),
            nonAlcoholic=True,
        )

        menu = build_bar_menu(False, self.bar)
        actual_groups = {
            entry["item"].name: (section["title"], group["label"])
            for section in menu["sections"]
            for group in section["groups"]
            for entry in group["items"]
        }
        for type_name, group in examples.items():
            with self.subTest(type_name=type_name):
                self.assertEqual(actual_groups[type_name], ("Specialøl", group))
        self.assertEqual(actual_groups[regular.name][0], "Almindelige flaskeøl")
        self.assertEqual(actual_groups[alcohol_free.name], ("Alkoholfri øl", None))
        self.assertEqual(menu["warnings"], [])

    def test_conflicting_locations_do_not_infer_a_group(self):
        other_shelf = self.make_shelf("Other", self.fridge)
        self.item("IPA", self.shelf, self.ipa)
        unknown = self.item("Mystery", self.shelf, order=1)
        self.item("Sour", other_shelf, self.sour)
        ShelfItem.objects.create(item=unknown, shelf=other_shelf, order=1)
        menu = build_bar_menu(False, self.bar)
        self.assertEqual(menu["sections"][-1]["title"], "Andet")
        self.assertEqual(menu["sections"][-1]["groups"][0]["items"][0]["item"], unknown)

    def test_unmapped_nearest_neighbour_is_not_skipped(self):
        unknown = self.item("Mystery", self.shelf, order=0)
        self.item(
            "Unmapped",
            self.shelf,
            BeerType.objects.create(name="Future style"),
            order=1,
        )
        self.item("IPA", self.shelf, self.ipa, order=2)
        menu = build_bar_menu(False, self.bar)
        other_items = [
            entry["item"]
            for group in menu["sections"][-1]["groups"]
            for entry in group["items"]
        ]
        self.assertIn(unknown, other_items)

    def test_options_require_barbaren_when_excluding_it(self):
        self.assertFalse(BarMenuOptionsForm({}).is_valid())
        self.assertTrue(BarMenuOptionsForm({"barbaren": self.bar.pk}).is_valid())
        self.assertTrue(BarMenuOptionsForm({"include_barbaren": "on"}).is_valid())

    def test_selected_categories_filter_warnings_without_changing_inference(self):
        unknown = self.item("Untyped", self.shelf, order=0, nonAlcoholic=True)
        self.item("IPA", self.shelf, self.ipa, order=1)
        orphan = Shelf.objects.create(name="Orphan")
        self.item(
            "Unmapped",
            orphan,
            BeerType.objects.create(name="Future style"),
        )

        menu = build_bar_menu(
            False,
            self.bar,
            categories=["alcohol_free_beer"],
            new_column_per_category=False,
        )
        self.assertEqual(
            [section["title"] for section in menu["sections"]], ["Alkoholfri øl"]
        )
        self.assertEqual([entry["item"] for entry in self.entries(menu)], [unknown])
        self.assertEqual(menu["warnings"], [unknown])
        self.assertEqual(menu["unassigned_shelves"], [])
        self.assertFalse(menu["new_column_per_category"])

        empty = build_bar_menu(False, self.bar, categories=[])
        self.assertEqual(empty["sections"], [])
        self.assertEqual(empty["warnings"], [])
        self.assertEqual(empty["unassigned_shelves"], [])

    def test_template_escapes_text_and_preserves_decimal_prices(self):
        self.item("A & B_50%", self.shelf, self.ipa)
        source = render_to_string(
            "barmenu/barmenu.tex", build_bar_menu(False, self.bar)
        )
        self.assertIn(r"A \& B\_50\%", source)
        self.assertIn("25,5", source)

    def test_template_starts_each_section_in_a_new_column(self):
        pilsner = BeerType.objects.create(name="Pilsner")
        rtd = BeerType.objects.create(name="RTD")
        self.item("Regular", self.shelf, pilsner, priceInDKK=Decimal("12"))
        self.item("Special IPA", self.shelf, self.ipa)
        self.item("Special Sour", self.shelf, self.sour)
        self.item("RTD", self.shelf, rtd)

        source = render_to_string(
            "barmenu/barmenu.tex", build_bar_menu(False, self.bar)
        )

        columns = source.split(r"\columnbreak")
        self.assertEqual(len(columns), 3)
        self.assertIn("Almindelige flaskeøl", columns[0])
        self.assertIn("Specialøl", columns[1])
        self.assertIn("IPA", columns[1])
        self.assertIn("Sour", columns[1])
        self.assertIn("Ready-to-drink", columns[2])

        continuous = render_to_string(
            "barmenu/barmenu.tex",
            build_bar_menu(False, self.bar, new_column_per_category=False),
        )
        self.assertNotIn(r"\columnbreak", continuous)
        self.assertIn("Almindelige flaskeøl", continuous)
        self.assertIn("Specialøl", continuous)
        self.assertIn("Ready-to-drink", continuous)

    def test_category_order_combines_with_selection_and_column_setting(self):
        self.item("Special", self.shelf, self.ipa)
        self.item("Cider", self.shelf, BeerType.objects.create(name="Cider"))
        self.item("Shot", self.shelf, BeerType.objects.create(name="Shots"))
        order = (
            ["rtd_cider"]
            + [
                key
                for key, _ in MENU_CATEGORY_CHOICES
                if key not in {"rtd_cider", "special_beer"}
            ]
            + ["special_beer"]
        )
        for column_break in (True, False):
            with self.subTest(column_break=column_break):
                menu = build_bar_menu(
                    False,
                    self.bar,
                    categories=["special_beer", "rtd_cider"],
                    category_order=order,
                    new_column_per_category=column_break,
                )
                self.assertEqual(
                    [section["title"] for section in menu["sections"]],
                    ["RTD og cider", "Specialøl"],
                )
                source = render_to_string("barmenu/barmenu.tex", menu)
                self.assertLess(source.index("RTD og cider"), source.index("Specialøl"))
                self.assertEqual(source.count(r"\columnbreak"), int(column_break))

        with self.assertRaises(ValueError):
            build_bar_menu(False, self.bar, category_order=["rtd_cider", "rtd_cider"])

    def test_product_images_are_prepared_and_missing_images_are_reported(self):
        image_data = BytesIO()
        Image.new("RGB", (800, 600), "blue").save(image_data, format="JPEG")
        with TemporaryDirectory() as media, TemporaryDirectory() as work:
            with self.settings(MEDIA_ROOT=media):
                pictured = self.item("Pictured", self.shelf, self.ipa)
                pictured.image.save(
                    "example.jpg",
                    SimpleUploadedFile("example.jpg", image_data.getvalue()),
                )
                missing = self.item("Missing", self.shelf, self.ipa)
                menu = build_bar_menu(False, self.bar)
                prepare_bar_menu_images(menu, work)

                entries = {entry["item"].pk: entry for entry in self.entries(menu)}
                self.assertTrue(
                    Path(entries[pictured.pk]["render_image_path"]).is_file()
                )
                with Image.open(entries[pictured.pk]["render_image_path"]) as image:
                    self.assertEqual(image.size, (320, 240))
                self.assertIsNone(entries[missing.pk]["render_image_path"])
                self.assertEqual(menu["image_warnings"], [missing])

    @skipUnless(
        shutil.which("latexmk") and shutil.which("pdfimages"),
        "LaTeX and pdfimages are required to measure PDF image sizes",
    )
    def test_pdf_limits_tall_wide_and_square_images(self):
        sizes = [(100, 500), (500, 100), (300, 300)]
        with TemporaryDirectory() as media, TemporaryDirectory() as work:
            with self.settings(MEDIA_ROOT=media):
                logo = Path(media) / "logo.png"
                Image.new("RGB", (40, 40), "blue").save(logo)
                for index, size in enumerate(sizes):
                    image_data = BytesIO()
                    Image.new("RGB", size, "red").save(image_data, format="PNG")
                    item = self.item(f"Product {index}", self.shelf, self.ipa)
                    item.image.save(
                        f"product-{index}.png",
                        SimpleUploadedFile(
                            f"product-{index}.png", image_data.getvalue()
                        ),
                    )
                menu = build_bar_menu(False, self.bar)
                menu["logo_path"] = logo.as_posix()
                pdf_path = generate_pdf(work, BarMenuContext(menu))
                output = subprocess.run(
                    ["pdfimages", "-list", pdf_path],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout

        measured = {}
        for line in output.splitlines()[2:]:
            columns = line.split()
            if len(columns) >= 14 and columns[2] == "image":
                width, height = int(columns[3]), int(columns[4])
                if (width, height) in {(64, 320), (320, 64), (300, 300)}:
                    measured[(width, height)] = (
                        max(width / int(columns[12]), height / int(columns[13])) * 25.4
                    )
        self.assertEqual(set(measured), {(64, 320), (320, 64), (300, 300)})
        for size_mm in measured.values():
            self.assertGreater(size_mm, 20.7)
            self.assertLess(size_mm, 21.1)


class BarMenuAdminTest(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.bar = Fridge.objects.create(name="BarBaren")
        self.shelf = Shelf.objects.create(name="Bar")
        FridgeShelfAssignment.objects.create(fridge=self.bar, shelf=self.shelf)
        item = Item.objects.create(
            name="Draft", type=BeerType.objects.create(name="IPA"), priceInDKK=25
        )
        ShelfItem.objects.create(shelf=self.shelf, item=item)
        self.model_admin = next(
            model_admin
            for model, model_admin in admin.site._registry.items()
            if model._meta.app_label == "items"
            and model._meta.model_name == "generate_bar_menu"
        )

    def dispatch(self, request):
        request._dont_enforce_csrf_checks = True
        with (
            patch.object(self.model_admin.admin_site, "each_context", return_value={}),
            patch.object(Printer, "is_connected", return_value=False),
        ):
            return self.model_admin.changelist_view(request)

    def test_default_preview_excludes_barbaren_and_preserves_option_in_pdf_url(self):
        request = self.factory.get("/admin/items/generate_bar_menu/")
        request.user = AnonymousUser()
        response = self.dispatch(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context_data["warnings"], [])
        self.assertIn(f"barbaren={self.bar.pk}", response.context_data["pdf_url"])
        self.assertNotIn("include_barbaren", response.context_data["pdf_url"])
        options = response.context_data["options_form"].cleaned_data
        self.assertTrue(options["new_column_per_category"])
        expected_order = [
            "regular_beer",
            "special_beer",
            "alcohol_free_beer",
            "rtd_cider",
            "drinks",
            "shots",
            "soft_drinks",
            "other",
        ]
        self.assertEqual(options["category_order"], expected_order)
        self.assertEqual(
            [
                choice.data["value"]
                for choice in response.context_data["category_choices"]
            ],
            expected_order,
        )
        self.assertEqual(
            parse_qs(urlsplit(response.context_data["pdf_url"]).query)[
                "category_order"
            ],
            expected_order,
        )
        self.assertEqual(
            set(options["categories"]),
            {
                value
                for value, _ in response.context_data["options_form"]
                .fields["categories"]
                .choices
            },
        )
        rendered = response.render().content.decode()
        self.assertIn('name="options_submitted" value="1"', rendered)
        self.assertIn('name="new_column_per_category"', rendered)
        self.assertIn('name="categories" value="rtd_cider"', rendered)
        self.assertIn('name="categories" value="shots"', rendered)

    def test_pdf_and_print_use_requested_options(self):
        printer = Printer.objects.create(name="Test")
        query = {"barbaren": self.bar.pk, "include_barbaren": "on"}
        generated_names = []

        def fake_pdf(work_dir, context):
            generated_names.append(
                [
                    entry["item"].name
                    for section in context.context["sections"]
                    for group in section["groups"]
                    for entry in group["items"]
                ]
            )
            path = Path(work_dir) / "barmenu.pdf"
            path.write_bytes(b"%PDF-test")
            return str(path)

        with (
            patch.object(items_admin, "generate_pdf", side_effect=fake_pdf),
            patch.object(Printer, "print", return_value="job-1") as print_pdf,
        ):
            response = self.dispatch(
                self.factory.get("/admin/items/generate_bar_menu/", {**query, "pdf": 1})
            )
            self.assertEqual(response.content, b"%PDF-test")
            self.assertEqual(response["Content-Type"], "application/pdf")
            request = self.factory.post(
                f"/admin/items/generate_bar_menu/?barbaren={self.bar.pk}&include_barbaren=on",
                {"printer": printer.pk},
            )
            response = self.dispatch(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context_data["job_id"], "job-1")
        self.assertEqual(generated_names, [["Draft"], ["Draft"]])
        print_pdf.assert_called_once()
        get_template(response.template_name)

    def test_pdf_rejects_missing_excluded_fridge(self):
        response = self.dispatch(
            self.factory.get("/admin/items/generate_bar_menu/", {"pdf": 1})
        )
        self.assertEqual(response.status_code, 400)

    def test_selected_categories_and_column_setting_survive_pdf_and_print(self):
        printer = Printer.objects.create(name="Test")
        cider = Item.objects.create(
            name="Cider", type=BeerType.objects.create(name="Cider"), priceInDKK=25
        )
        ShelfItem.objects.create(shelf=self.shelf, item=cider)
        query = {
            "options_submitted": "1",
            "barbaren": self.bar.pk,
            "include_barbaren": "on",
            "categories": ["special_beer", "rtd_cider"],
            "category_order": ["rtd_cider"]
            + [
                key
                for key, _ in MENU_CATEGORY_CHOICES
                if key not in {"rtd_cider", "special_beer"}
            ]
            + ["special_beer"],
        }
        with patch.object(items_admin, "prepare_bar_menu_images"):
            response = self.dispatch(
                self.factory.get("/admin/items/generate_bar_menu/", query)
            )
        form = response.context_data["options_form"]
        self.assertTrue(form.is_valid())
        self.assertFalse(form.cleaned_data["new_column_per_category"])
        self.assertEqual(form.cleaned_data["categories"], ["special_beer", "rtd_cider"])
        self.assertEqual(form.cleaned_data["category_order"], query["category_order"])
        self.assertEqual(
            parse_qs(urlsplit(response.context_data["pdf_url"]).query)["categories"],
            ["special_beer", "rtd_cider"],
        )
        self.assertEqual(
            parse_qs(urlsplit(response.context_data["options_url"]).query)[
                "category_order"
            ],
            query["category_order"],
        )
        self.assertEqual(
            parse_qs(urlsplit(response.context_data["pdf_url"]).query)[
                "category_order"
            ],
            query["category_order"],
        )
        rendered = response.render().content.decode()
        self.assertLess(
            rendered.index('name="category_order" value="rtd_cider"'),
            rendered.index('name="category_order" value="special_beer"'),
        )
        generated = []

        def fake_pdf(work_dir, context):
            generated.append(context.context)
            path = Path(work_dir) / "barmenu.pdf"
            path.write_bytes(b"%PDF-test")
            return str(path)

        with (
            patch.object(items_admin, "generate_pdf", side_effect=fake_pdf),
            patch.object(Printer, "print", return_value="job-1"),
        ):
            pdf_response = self.dispatch(
                self.factory.get(response.context_data["pdf_url"])
            )
            print_response = self.dispatch(
                self.factory.post(
                    response.context_data["options_url"], {"printer": printer.pk}
                )
            )
        self.assertEqual(pdf_response.status_code, 200)
        self.assertEqual(print_response.status_code, 200)
        for menu in generated:
            self.assertFalse(menu["new_column_per_category"])
            self.assertEqual(
                [section["title"] for section in menu["sections"]],
                ["RTD og cider", "Specialøl"],
            )
            self.assertEqual(
                menu["sections"][0]["groups"][0]["items"][0]["item"].name, "Cider"
            )
            self.assertEqual(
                menu["sections"][1]["groups"][0]["items"][0]["item"].name, "Draft"
            )
        self.assertEqual(len(generated), 2)

    def test_no_categories_selected_remains_empty_in_pdf_url(self):
        query = {
            "options_submitted": "1",
            "barbaren": self.bar.pk,
            "include_barbaren": "on",
        }
        response = self.dispatch(
            self.factory.get("/admin/items/generate_bar_menu/", query)
        )
        self.assertEqual(
            response.context_data["options_form"].cleaned_data["categories"], []
        )
        pdf_query = parse_qs(urlsplit(response.context_data["pdf_url"]).query)
        self.assertEqual(pdf_query["options_submitted"], ["1"])
        self.assertNotIn("categories", pdf_query)
        with patch.object(items_admin, "generate_pdf") as generate:

            def fake_pdf(work_dir, context):
                self.assertEqual(context.context["sections"], [])
                path = Path(work_dir) / "barmenu.pdf"
                path.write_bytes(b"%PDF-test")
                return str(path)

            generate.side_effect = fake_pdf
            pdf_response = self.dispatch(
                self.factory.get(response.context_data["pdf_url"])
            )
        self.assertEqual(pdf_response.status_code, 200)

    def test_pdf_rejects_unknown_category(self):
        response = self.dispatch(
            self.factory.get(
                "/admin/items/generate_bar_menu/",
                {
                    "pdf": "1",
                    "options_submitted": "1",
                    "include_barbaren": "on",
                    "categories": ["invalid"],
                },
            )
        )
        self.assertEqual(response.status_code, 400)

    def test_pdf_rejects_invalid_category_order(self):
        keys = [key for key, _ in MENU_CATEGORY_CHOICES]
        for order in (keys[:-1], keys[:-1] + keys[:1], keys[:-1] + ["invalid"]):
            with self.subTest(order=order):
                response = self.dispatch(
                    self.factory.get(
                        "/admin/items/generate_bar_menu/",
                        {
                            "pdf": "1",
                            "options_submitted": "1",
                            "include_barbaren": "on",
                            "category_order": order,
                        },
                    )
                )
                self.assertEqual(response.status_code, 400)

        response = self.dispatch(
            self.factory.get(
                "/admin/items/generate_bar_menu/",
                {
                    "options_submitted": "1",
                    "include_barbaren": "on",
                    "category_order": keys[:-1],
                },
            )
        )
        self.assertIn("category_order", response.context_data["options_form"].errors)
        self.assertIsNone(response.context_data["pdf_url"])
