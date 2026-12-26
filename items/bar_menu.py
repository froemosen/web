from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from unicodedata import combining, normalize

from django import forms
from django.conf import settings
from django.db.models import Prefetch
from django.utils import timezone
from PIL import Image
from unfold.contrib.forms.widgets import UnfoldAdminSelectWidget

from .models import Fridge, FridgeShelfAssignment, ShelfItem
from .shelf_labels import get_printable_image_path

# Type names are maintained in the item administration. Unmapped types are
# displayed under "Andet" until they are added here.
BEER_GROUPS = (
    (
        "Pilsner / Blonde",
        (
            "Pilsner",
            "Pils",
            "Czech Pilsner",
            "German Pilsner",
            "Classic",
            "Juleøl",
            "Blonde",
            "Blonde Ale",
        ),
    ),
    (
        "Lager",
        (
            "Lager",
            "Helles",
            "Münchner Helles",
            "Vienna Lager",
            "Amber Lager",
            "Dunkel",
            "Dark Lager",
            "Schwarzbier",
            "Märzen",
            "Marzen",
        ),
    ),
    ("Bock", ("Bock", "Doppelbock", "Maibock", "Eisbock")),
    (
        "IPA og Pale Ale",
        (
            "IPA",
            "India Pale Ale",
            "NEIPA",
            "DIPA",
            "TIPA",
            "New England IPA",
            "Hazy IPA",
            "West Coast IPA",
            "East Coast IPA",
            "American IPA",
            "Session IPA",
            "Double IPA",
            "Imperial IPA",
            "Double IPA",
            "Triple IPA",
            "Black IPA",
            "White IPA",
            "Pale Ale",
            "American Pale Ale",
            "APA",
        ),
    ),
    (
        "Ale",
        (
            "Ale",
            "Belgian Ale",
            "Golden Ale",
            "Amber Ale",
            "Brown Ale",
            "Red Ale",
            "Irish Red Ale",
            "English Ale",
            "Scottish Ale",
            "Bitter",
            "ESB",
        ),
    ),
    (
        "Belgisk øl",
        (
            "Dubbel",
            "Belgian Dubbel",
            "Tripel",
            "Belgian Tripel",
            "Quadrupel",
            "Belgian Quadrupel",
            "Belgian Strong Ale",
            "Saison",
            "Farmhouse Ale",
        ),
    ),
    (
        "Hvedeøl",
        (
            "Hvede / Weissbier",
            "Hvede",
            "Hvedeøl",
            "Weissbier",
            "Weizen",
            "Hefeweizen",
            "Dunkelweizen",
            "Wheat Beer",
            "Blanc",
            "Blanche",
            "Witbier",
            "Wit",
            "Belgian white",
        ),
    ),
    (
        "Sour",
        (
            "Sour",
            "Sour Ale",
            "Gose",
            "Lambic",
            "Gueuze",
            "Geuze",
            "Kriek",
            "Berliner Weisse",
            "Berliner Weiße",
            "Wild Ale",
        ),
    ),
    (
        "Stout / porter",
        (
            "Stout",
            "Imperial Stout",
            "Russian Imperial Stout",
            "Milk Stout",
            "Oatmeal Stout",
            "Dry Stout",
            "Porter",
            "Baltic Porter",
            "Robust Porter",
        ),
    ),
)
REGULAR_BEER_SECTION = 0
SPECIAL_BEER_SECTION = 1
ALCOHOL_FREE_BEER_SECTION = 2
MENU_TYPES = (
    ("regular_beer", "Almindelige flaskeøl", (("Flaskeøl", ()),)),
    ("special_beer", "Specialøl", BEER_GROUPS),
    ("alcohol_free_beer", "Alkoholfri øl", ((None, ("Non-Alcoholic",)),)),
    (
        "rtd_cider",
        "RTD og cider",
        (("Ready-to-drink", ("RTD",)), ("Cider", ("Cider",))),
    ),
    (
        "drinks",
        "Drinks",
        (("Drinks", ("Mixed Drink",)), ("Mixed Shots", ("Mixed Shots",))),
    ),
    ("shots", "Shots", (("Shots", ("Shots",)),)),
    (
        "soft_drinks",
        "Sodavand og andet",
        (
            ("Sodavand", ("Soda",)),
            ("Energidrik", ("Energy Drink",)),
            ("Juice", ("Juice",)),
            ("Kakaomælk", ("Chocolate Milk",)),
        ),
    ),
)

TYPE_GROUPS = {
    name.casefold(): (section_index, group_index)
    for section_index, (_, _, groups) in enumerate(MENU_TYPES)
    if section_index != ALCOHOL_FREE_BEER_SECTION
    for group_index, (_, names) in enumerate(groups)
    for name in names
}
TYPE_GROUPS["non-alcoholic"] = (ALCOHOL_FREE_BEER_SECTION, 0)
OTHER_SECTION = len(MENU_TYPES)
MENU_CATEGORY_CHOICES = tuple((key, title) for key, title, _ in MENU_TYPES) + (
    ("other", "Andet"),
)
REGULAR_BEER_PRICE = Decimal("12.00")


def _name_sort_key(name):
    # Danish letters follow Z, independently of the server's locale.
    letters_after_z = {"æ": 0x110000, "ø": 0x110001, "å": 0x110002}
    weights = []
    for char in normalize("NFC", name.strip().casefold()):
        if char in letters_after_z:
            weights.append(letters_after_z[char])
        else:
            weights.extend(ord(c) for c in normalize("NFD", char) if not combining(c))
    return tuple(weights)


class BarMenuOptionsForm(forms.Form):
    include_barbaren = forms.BooleanField(required=False, label="Inkluder BarBaren")
    barbaren = forms.ModelChoiceField(
        queryset=Fridge.objects.all(),
        required=False,
        label="BarBaren-køleskab",
        help_text="Vælg hvilket køleskab der hører til BarBaren.",
        widget=UnfoldAdminSelectWidget,
    )
    new_column_per_category = forms.BooleanField(
        required=False,
        initial=True,
        label="Start hver kategori i en ny kolonne",
    )
    categories = forms.MultipleChoiceField(
        choices=MENU_CATEGORY_CHOICES,
        required=False,
        initial=[key for key, _ in MENU_CATEGORY_CHOICES],
        label="Kategorier",
        widget=forms.CheckboxSelectMultiple,
    )
    category_order = forms.MultipleChoiceField(
        choices=MENU_CATEGORY_CHOICES,
        required=False,
        widget=forms.MultipleHiddenInput,
    )

    def clean_category_order(self):
        order = self.cleaned_data["category_order"]
        keys = [key for key, _ in MENU_CATEGORY_CHOICES]
        if self.add_prefix("category_order") not in self.data:
            return keys
        if len(order) != len(keys) or set(order) != set(keys):
            raise forms.ValidationError("Kategorierækkefølgen er ugyldig.")
        return order

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("include_barbaren") and not cleaned.get("barbaren"):
            self.add_error("barbaren", "Vælg BarBaren for at udelade den fra menuen.")
        return cleaned


def _type_group(item):
    if not item.type_id:
        return None
    group = TYPE_GROUPS.get(item.type.name.strip().casefold())
    if group and group[0] == SPECIAL_BEER_SECTION:
        if item.nonAlcoholic:
            return (ALCOHOL_FREE_BEER_SECTION, 0)
        if item.priceInDKK == REGULAR_BEER_PRICE or "valgfri" in item.name.casefold():
            return (REGULAR_BEER_SECTION, 0)
    return group


def build_bar_menu(
    include_barbaren,
    barbaren,
    categories=None,
    new_column_per_category=True,
    category_order=None,
):
    category_keys = tuple(key for key, _ in MENU_CATEGORY_CHOICES)
    if category_order is None:
        category_order = category_keys
    if len(category_order) != len(category_keys) or set(category_order) != set(
        category_keys
    ):
        raise ValueError("Invalid menu category order")
    selected_categories = set(category_keys if categories is None else categories)
    unknown_categories = selected_categories.difference(category_keys)
    if unknown_categories:
        raise ValueError(f"Unknown menu categories: {sorted(unknown_categories)}")

    assignments = FridgeShelfAssignment.objects.select_related("fridge").order_by(
        "fridge__order", "fridge__name", "order", "pk"
    )
    shelf_items = (
        ShelfItem.objects.filter(item__inStock=True)
        .select_related("item", "item__type", "item__brewery", "shelf")
        .prefetch_related(Prefetch("shelf__fridge_assignments", queryset=assignments))
        .distinct()
        .order_by("shelf_id", "order", "item__name", "pk")
    )

    shelves = defaultdict(list)
    entries = {}
    for shelf_item in shelf_items:
        shelf_assignments = list(shelf_item.shelf.fridge_assignments.all())
        fridges = [
            assignment.fridge
            for assignment in shelf_assignments
            if include_barbaren or assignment.fridge_id != barbaren.pk
        ]
        if shelf_assignments and not fridges:
            continue
        item = shelf_item.item
        entry = entries.setdefault(
            item.pk,
            {"item": item, "locations": {}, "hints": [], "unassigned_shelves": {}},
        )
        if not shelf_assignments:
            entry["unassigned_shelves"][shelf_item.shelf_id] = shelf_item.shelf
        for fridge in fridges:
            entry["locations"][fridge.pk] = fridge
        shelves[shelf_item.shelf_id].append(entry)

    for shelf in shelves.values():
        for index, entry in enumerate(shelf):
            if entry["item"].type_id:
                continue
            candidates = [
                (abs(index - other_index), other)
                for other_index, other in enumerate(shelf)
                if other["item"].type_id
            ]
            if candidates:
                distance = min(candidate[0] for candidate in candidates)
                nearest = [other for d, other in candidates if d == distance]
                entry["hints"].append(nearest[0] if len(nearest) == 1 else None)
            else:
                entry["hints"].append(None)

    groups = defaultdict(list)
    warnings = []
    unassigned_shelves = {}
    for entry in entries.values():
        item = entry["item"]
        group = _type_group(item)
        unknown_type = group is None
        if group is None:
            if not item.type_id and entry["hints"]:
                hints = entry["hints"]
                if all(hint is not None for hint in hints):
                    hint_groups = {_type_group(hint["item"]) for hint in hints}
                    if len(hint_groups) == 1 and None not in hint_groups:
                        group = hint_groups.pop()
                        if item.nonAlcoholic and group[0] in (
                            REGULAR_BEER_SECTION,
                            SPECIAL_BEER_SECTION,
                        ):
                            group = (ALCOHOL_FREE_BEER_SECTION, 0)
        if group is None:
            group = (OTHER_SECTION, 0)
        if category_keys[group[0]] not in selected_categories:
            continue
        if unknown_type:
            warnings.append(item)
        unassigned_shelves.update(entry.pop("unassigned_shelves"))
        entry["locations"] = sorted(
            entry["locations"].values(), key=lambda fridge: (fridge.order, fridge.name)
        )
        groups[group].append(entry)

    sections = []
    for category_key in category_order:
        section_index = category_keys.index(category_key)
        section_groups = []
        section_group_indexes = sorted(
            index for section, index in groups if section == section_index
        )
        for group_index in section_group_indexes:
            items = groups[(section_index, group_index)]
            items.sort(
                key=lambda entry: (_name_sort_key(entry["item"].name), entry["item"].pk)
            )
            label = (
                MENU_TYPES[section_index][2][group_index][0]
                if section_index < OTHER_SECTION
                else "Uden kendt kategori"
            )
            section_groups.append({"label": label, "items": items})
        if section_groups:
            title = (
                MENU_TYPES[section_index][1]
                if section_index < OTHER_SECTION
                else "Andet"
            )
            sections.append({"title": title, "groups": section_groups})

    return {
        "sections": sections,
        "new_column_per_category": new_column_per_category,
        "warnings": sorted(warnings, key=lambda item: item.name.casefold()),
        "unassigned_shelves": sorted(
            unassigned_shelves.values(), key=lambda shelf: shelf.name.casefold()
        ),
        "logo_path": (Path(settings.STATIC_ROOT) / "images" / "logo.png").as_posix(),
        "menu_date": timezone.localdate(),
    }


class BarMenuContext:
    file_name = "barmenu"
    file_path = "barmenu/barmenu.tex"

    def __init__(self, context):
        self.context = context

    def get_context_for_work_dir(self, work_dir):
        prepare_bar_menu_images(self.context, work_dir)
        return self.context


def prepare_bar_menu_images(menu, work_dir):
    warnings = []
    for section in menu["sections"]:
        for group in section["groups"]:
            for entry in group["items"]:
                entry["render_image_path"] = get_printable_image_path(
                    entry["item"], work_dir
                )
                if entry["render_image_path"]:
                    with Image.open(entry["render_image_path"]) as image:
                        image.thumbnail((320, 320), Image.Resampling.LANCZOS)
                        image.save(entry["render_image_path"], format="PNG")
                    entry["render_image_path"] = Path(
                        entry["render_image_path"]
                    ).as_posix()
                if not entry["render_image_path"]:
                    warnings.append(entry["item"])
    menu["image_warnings"] = sorted(warnings, key=lambda item: item.name.casefold())
