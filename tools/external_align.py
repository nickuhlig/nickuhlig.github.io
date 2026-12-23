#!/usr/bin/env python3
"""
Aligns a recipe parsed from another site (external_recipes.parse_page) with THIS library's record
format, so it enters the library looking like every other recipe and the exporters, menu selection,
restriction filters and web page need no special cases. It runs during the fetch (seriouseats_scraper.py
--align); nothing downstream has to know where a recipe came from.

WHAT IT PRODUCES  one family = two records (the library's usual US/Metric pair):
    US      id = family id (the registry id)        units "US"      unit_family_id 2   position 0
    Metric  id = family id + 71                     units "Metric"  unit_family_id 1   position 1
  (family ids come from the 5,000,000 block described in external_recipes.py; +71 never lands on another id)
  with the same fields as an Albertsons-native record, plus a few the exporters pass through when present
  (description, notes) and some that are just kept (author, thumbnail_image_url).

UNITS, matching Mealime's own Metric recipes (measured on the library's real US/Metric pairs):
  * spoons and cups stay (tsp / tbsp / cup), spelled the library's way ("1 tablespoon" -> "1 tbsp");
  * lb -> kg (two decimals), oz -> g (whole), fl oz -> ml (whole), inch -> cm (nearest half);
  * when the page gives its own metric figure in brackets ("6 ounces (170 g)") that figure is used; the
    conversion only fills the gaps -- so no invented number ever overrides the author's;
  * US recipes carry NO metric figures (the bracketed metric is removed, in ingredients and in directions);
  * temperatures: US "425°F"; Metric "220°C" -- but OVEN temperatures keep the Fahrenheit in brackets in the
    Metric recipe too, "220°C (425°F)", because ovens in metric countries are often still Fahrenheit.

INGREDIENTS  each page line is parsed from its text (the page's own span markup is unreliable: it tags
  "apple," as a name and "peeled," as a unit) into  quantity | name | prep  and then
  * short prep text is folded into the name after a comma, as Mealime does ("onion, finely sliced"); long
    prep and cross-references are dropped (the directions cover them);
  * optional / serving-suggestion lines ("... for serving", "as garnish", "optional") are NOT ingredients:
    they go to `notes`, so they never affect restrictions or diet types ("plus more ..." lines are real
    ingredients and stay);
  * `ingredient_id` is set HERE, on the clean name, against ingredient_master.json (new names are added
    with violates null for you to decide); "A or B" lines keep the FIRST as the ingredient and list the rest
    in the notes ("Optional substitutions: A → B"), so substitutions never affect restrictions;
  * a count of sized pieces ("Four 5- to 6-ounce thighs") becomes one weight (the high end of a range times the
    count); packages (cans, jars...) keep "2 (28 oz) cans". Any weight of 16 oz or more is written in pounds, to
    the nearest 1/4 lb;
  * section headings are dropped (the directions carry labels such as "Make the Broth:").

Everything that needed a judgement call is recorded in the review report (external_review_report.json).
"""

import csv
import dataclasses
import json
import math
import re
import shutil
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from compound_amounts import single_amount
from diet_rules import fill_missing_flags, recipe_menu_types, suggest_flags
from external_recipes import active_minutes, metric_id, parse_page, slugify, total_time_note
from fetch_albertsons_native_recipes import format_quantity_number
from ingredient_master import IngredientMaster, load_master, master_path_for, name_key, protected_qualifiers, save_master
from ingredient_prep_pipeline import prep_records

SOURCE = "seriouseats"
VULGAR = {"½": .5, "⅓": 1 / 3, "⅔": 2 / 3, "¼": .25, "¾": .75, "⅕": .2, "⅖": .4, "⅗": .6, "⅘": .8,
          "⅙": 1 / 6, "⅚": 5 / 6, "⅛": .125, "⅜": .375, "⅝": .625, "⅞": .875}
VG = "".join(VULGAR)
NUM = rf"(?:\d+\s+\d+/\d+|\d+/\d+|\d+\s*[{VG}]|[{VG}]|\d+(?:\.\d+)?)"
RANGE_SEP = r"\s*(?:-\s*to|to|-|–|—)\s*"

# --- grams / ml per imperial unit (the factors Mealime's own Metric recipes use) --------------------------
G_PER_OZ, G_PER_LB, ML_PER_FL_OZ, CM_PER_INCH = 28.3495, 453.592, 29.5735, 2.54
ML_PER = {"quart": 946.353, "pint": 473.176, "gallon": 3785.41}

UNIT_MAP = {
    "tablespoon": "tbsp", "tablespoons": "tbsp", "tbsp": "tbsp", "tbsps": "tbsp", "tbs": "tbsp", "tbl": "tbsp",
    "teaspoon": "tsp", "teaspoons": "tsp", "tsp": "tsp", "tsps": "tsp",
    "cup": "cup", "cups": "cup",
    "ounce": "oz", "ounces": "oz", "oz": "oz",
    "pound": "lb", "pounds": "lb", "lb": "lb", "lbs": "lb",
    "gram": "g", "grams": "g", "g": "g", "kilogram": "kg", "kilograms": "kg", "kg": "kg",
    "milliliter": "ml", "milliliters": "ml", "millilitre": "ml", "millilitres": "ml", "ml": "ml",
    "liter": "l", "liters": "l", "litre": "l", "litres": "l", "l": "l",
    "quart": "quart", "quarts": "quart", "pint": "pint", "pints": "pint", "gallon": "gallon", "gallons": "gallon",
    "inch": "inch", "inches": "inch", "cm": "cm", "centimeter": "cm", "centimeters": "cm",
}
SPELLED_OUT = {"tbsp", "tsp", "cup", "oz", "lb", "quart", "pint", "gallon", "inch"}   # US units that may need converting
SIZE_WORDS = {"small", "medium", "large", "extra-large", "big", "generous", "fat", "smaller", "larger"}   # "whole" is handled separately: "2 whole heads" vs "whole peeled tomatoes"
SIZE_RE = r"small|medium|large|extra[- ]large|jumbo|big"
# words that only describe (no noun): a name made of nothing else is really the start of "adjectives, noun"
LEADING_ADJECTIVES = {"cubed", "sweet", "ripe", "fresh", "firm", "soft", "hard", "hot", "mild", "spicy", "bitter", "sour", "crisp", "crunchy",
                      "tender", "juicy", "sliced", "chopped", "diced", "minced", "shredded", "grated", "dried", "raw", "cooked", "frozen",
                      "large", "small", "medium", "thick", "thin", "lean", "fatty", "young", "baby", "mini", "whole", "toasted", "roasted",
                      "packed", "loosely", "firmly", "tightly", "lightly", "roughly", "finely", "coarsely", "thinly", "freshly",
                      "extra-virgin", "fruity", "red", "green", "yellow", "orange", "white", "black", "purple", "golden",
                      "trimmed", "peeled", "seeded", "cored", "stemmed", "pitted", "halved", "quartered", "deveined", "scrubbed",
                      "shucked", "crusty", "prepared", "round", "plump", "good", "scaled", "gutted", "slivered", "mashed", "spotty", "tart", "underripe", "slightly", "scraped", "well-trimmed", "unbroken", "oval-shaped", "dense", "stale", "crustless", "cold", "defrosted", "thawed", "very"}
# (singular, plural) the library's way: "1 clove", "2 cloves"
COUNT_FORMS = {}
for _s, _p in [("clove", "cloves"), ("head", "heads"), ("sprig", "sprigs"), ("stalk", "stalks"), ("slice", "slices"),
               ("piece", "pieces"), ("leaf", "leaves"), ("strip", "strips"), ("can", "cans"), ("bunch", "bunches"),
               ("pinch", "pinches"), ("dash", "dashes"), ("knob", "knobs"), ("segment", "segments"), ("rib", "ribs"),
               ("sheet", "sheets"), ("stick", "sticks"), ("stem", "stems"), ("wedge", "wedges"), ("ear", "ears"),
               ("fillet", "fillets"), ("pkg", "pkgs"), ("package", "pkgs"), ("jar", "jars"), ("bulb", "bulbs"),
               ("round", "rounds"), ("handful", "handfuls"), ("bottle", "bottles"), ("bag", "bags"), ("box", "boxes"),
               ("container", "containers"), ("cube", "cubes"), ("drop", "drops"), ("serving", "servings"),
               ("scoop", "scoops"), ("shot", "shots"), ("block", "blocks"), ("envelope", "envelopes"), ("packet", "packets"),
               ("dozen", "dozen"), ("loaf", "loaves"), ("rack", "racks"), ("portion", "portions"), ("chunk", "chunks"), ("link", "links"), ("foot", "feet"), ("slab", "slabs"), ("pack", "packs"), ("grinding", "grindings"), ("brick", "bricks"), ("hunk", "hunks"), ("grind", "grinds"), ("log", "logs"), ("square", "squares"), ("pod", "pods"), ("vessel", "vessels")]:
    COUNT_FORMS[_s] = (_s if _s != "package" else "pkg", _p)
    COUNT_FORMS[_p] = COUNT_FORMS[_s]
COUNT_FORMS["packages"] = COUNT_FORMS["package"]                  # "2 (16-ounce) packages potato gnocchi"
ADVERB_OR_PREP_WORDS = {"sliced", "chopped", "diced", "minced", "grated", "shredded", "crushed", "peeled", "trimmed",
                        "halved", "quartered", "cubed", "torn", "cored", "seeded", "drained", "rinsed", "thinly", "thickly",
                        "finely", "roughly", "coarsely", "very", "freshly", "lightly", "firmly", "loosely", "skin-on",
                        "boneless", "skinless", "fresh", "ripe", "cooked", "raw", "frozen", "packed", "heaping", "level", "squeezed",
                        "unpeeled", "zested", "juiced", "unseeded"}


# --- number helpers ----------------------------------------------------------------------------------------------

def parse_number(text: str) -> float | None:
    text = text.strip()
    total, ok = 0.0, False
    for tok in re.findall(rf"\d+/\d+|\d+(?:\.\d+)?|[{VG}]", text):
        if "/" in tok:
            a, b = tok.split("/")
            total += int(a) / int(b)
        elif tok in VULGAR:
            total += VULGAR[tok]
        else:
            total += float(tok)
        ok = True
    return total if ok else None


def fmt_number(n: float) -> str:
    return format_quantity_number(n)


def fmt_range(lo: float, hi: float | None) -> str:
    return fmt_number(lo) if hi is None else f"{fmt_number(lo)} to {fmt_number(hi)}"


def round_half_cm(cm: float) -> float:
    return round(cm * 2) / 2


# --- metric formatting (Mealime's conventions) ------------------------------------------------------------------------

def g_text(grams: float) -> str:
    return f"{round(grams / 1000, 2):g} kg" if grams >= 1000 else f"{round(grams):g} g"


def kg_text(grams: float) -> str:
    return f"{round(grams / 1000, 2):g} kg"


def ml_text(ml: float) -> str:
    return f"{round(ml):g} ml"


def cm_text(cm: float) -> str:
    return f"{fmt_number(round_half_cm(cm))} cm"


METRIC_RE = re.compile(r"(?:~|about\s+|approximately\s+|approx\.?\s+)?(\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)\s*(kg|g|ml|l|cm|mm|grams?|kilograms?|milliliters?|millilitres?|liters?|litres?)\b", re.I)
METRIC_UNIT = {"kg": "kg", "kilogram": "kg", "kilograms": "kg", "g": "g", "gram": "g", "grams": "g", "ml": "ml", "milliliter": "ml",
               "milliliters": "ml", "millilitre": "ml", "millilitres": "ml", "l": "l", "liter": "l", "liters": "l", "litre": "l",
               "litres": "l", "cm": "cm", "mm": "mm"}


def metric_part(text: str) -> tuple[float, str] | None:
    """The metric measure inside a bracket's text ("3-ounce; 85 g" -> (85, 'g'); '15 ml' -> (15, 'ml'))."""
    m = METRIC_RE.search(text)
    return (parse_number(m.group(1)) or 0.0, METRIC_UNIT[m.group(2).lower()]) if m else None


IMPERIAL_IN_PAREN = re.compile(rf"({NUM})\s*-?\s*(fluid ounces?|fl\.? ?oz\.?|ounces?|oz\.?|pounds?|lbs?\.?|inch(?:es)?|cups?|quarts?|pints?)\b", re.I)


def imperial_part(text: str) -> tuple[float, str] | None:
    """The imperial measure inside a bracket's text ("28-ounce" -> (28, 'oz'))."""
    m = IMPERIAL_IN_PAREN.search(text)
    if not m:
        return None
    word = re.sub(r"[.\s]", "", m.group(2).lower())
    unit = "fl oz" if word.startswith("fl") or word.startswith("fluid") else UNIT_MAP.get(word.rstrip("s"), UNIT_MAP.get(word))
    return (parse_number(m.group(1)) or 0.0, unit) if unit else None


def metric_value_to_library(value: float, unit: str, us_unit: str) -> str:
    """The author's metric figure, written in the unit Mealime uses for that kind of measure."""
    grams = value * 1000 if unit == "kg" else value if unit == "g" else None
    ml = value * 1000 if unit == "l" else value if unit == "ml" else None
    if unit == "cm":
        return cm_text(value)
    if unit == "mm":
        return cm_text(value / 10)
    if us_unit == "lb" and grams is not None:
        return kg_text(grams)
    if grams is not None:
        return g_text(grams)
    return ml_text(ml)


def convert_us_to_metric(amount: float, unit: str) -> str | None:
    """Table fallback for the imperial units Mealime converts; None for anything else."""
    if unit == "lb":
        return kg_text(amount * G_PER_LB)
    if unit == "oz":
        return g_text(amount * G_PER_OZ)
    if unit == "fl oz":
        return ml_text(amount * ML_PER_FL_OZ)
    if unit in ML_PER:
        return ml_text(amount * ML_PER[unit])
    if unit == "inch":
        return cm_text(amount * CM_PER_INCH)
    return None


# --- ingredient line parsing --------------------------------------------------------------------------------------------

AMOUNT_RE = re.compile(rf"^(?P<a>{NUM})(?:{RANGE_SEP}(?P<b>{NUM}))?(?=\s|\(|$)")
TOKEN_RE = re.compile(r"\([^)]*\)|[^\s()]+")
OPTIONAL_RE = re.compile(r"\boptional\b", re.I)
SERVING_RE = re.compile(r"\b(?:for|as(?:\s+an?)?|to)\s+(?:serv(?:ing|e)|garnish(?:ing)?)\b|\b(?:for|as(?:\s+an?)?)\s+topping\b|\bto top\b(?!\s+(?:or|and|round|sirloin))|\bfor\s+(?:dipping|sprinkling)\b|\bas\s+desired\b", re.I)
# ("such as top or bottom sirloin" is not a serving suggestion)
PLUS_MORE_RE = re.compile(r"\bplus\s+(more|extra|additional)\b", re.I)
A_PINCH_RE = re.compile(r"^(?:(?:a|an|one)\s+)?(?:(large|small|big|generous|good|healthy|heaping|scant|tiny|little)\s+)?(pinch|dash|handful|splash|drizzle|dab)(?:\s+of)?\s+", re.I)
# "a pinch of salt", "Pinch kosher salt", "Large handful chopped cilantro", "Small dab prepared wasabi": the size word is part of the quantity
CROSS_REF_RE = re.compile(r"\bmade through step \d+\b|\(\s*(?:see|below|above)[^)]*\)|\b(?:see|noted?)\s+(?:note|notes|below|above|recipe)\b|\((?:above|below)\)", re.I)


# "Canola, vegetable, or olive oil" / "basil, cilantro, and/or mint leaves": a comma list of alternatives (no digits, no
# prepared-ingredient words like "peeled"/"diced"), which would otherwise be cut at its first comma
_LIST_ITEM = r"(?![^,]*\b(?!\w*seed\b)\w{3,}(?:ed|ly)\b)[A-Za-z][A-Za-z'’ -]{1,30}?"      # (grapeseed is a name, not a participle)
# preparation described after the name without a comma: "onion grated on a microplane grater", "potatoes peeled and cut into chunks"
PREPARED_TAIL = (r"\s+(?:(?:(?:lightly|well|finely|roughly|coarsely|thinly)\s+)?(?:grated|peeled|trimmed|cored|seeded|halved|quartered|cubed|crushed|drained|rinsed|thawed|softened|beaten|sifted)"
                 r"\s+(?:on|and|into|in|at|to|with|lengthwise|crosswise|if)|(?:cut|sliced|diced|chopped|julienned)\s+(?:into|in|at|to|lengthwise|crosswise)|"
                 r"(?:stirred|mixed|whisked|dissolved|combined|blended)\s+(?:in|into|with)|dissolved\b)\b.*$")
LIST_OF_ALTERNATIVES_RE = re.compile(rf"^((?:{_LIST_ITEM}, ){{1,4}}(?:{_LIST_ITEM} )?(?:and/or |or ){_LIST_ITEM}(?= *(?:,|$)))( ?.*)$")
GARNISH_LINE_RE = re.compile(r"^\s*(?:garnish(?:es)?\s*:|toppings?\b)|\bof your choice\b|\bany of the following\b|\bcomposed of\b", re.I)
# "Garnish: mint sprig", "Toppings of your choice, ...", "Vegetables of your choice"


RECIPE_REF_RE = re.compile(r"^\s*(?:\S+\s+)?(?:recipes?|batch(?:es)?)\b", re.I)


def is_optional_line(raw: str) -> bool:
    if RECIPE_REF_RE.match(raw):          # "1 recipe Choux Pastry (made with ... the optional sugar)": "optional" in a bracket is about that recipe
        raw = re.sub(r"\([^)]*\)", "", raw)
    if OPTIONAL_RE.search(raw) or GARNISH_LINE_RE.search(raw):
        return True
    return bool(SERVING_RE.search(raw)) and not PLUS_MORE_RE.search(raw)


NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
                "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
                "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20}
NUMBER_WORD_RE = "|".join(NUMBER_WORDS)
PRODUCT_ATTRIBUTES = r"boneless|skinless|bone-in|skin-on|shell-on|head-on|boned-out"
PLUS_AMOUNT_RE = re.compile(rf"(?:,\s*|\s+)plus\s+(?=(?:\d|[{VG}]|a\s|an\s|(?:{NUMBER_WORD_RE})\s))", re.I)


PREP_VERBS = "sliced|chopped|minced|slivered|diced|grated|shredded|julienned|crushed|torn|cubed|shaved"   # a choice of cut: "slivered or chopped"


_PREP_VERB = (r"(?:(?:very|finely|coarsely|roughly|thinly|freshly|lightly|peeled\s+and)\s+)*(?:chopped|grated|minced|sliced|torn|diced|shredded|crushed|slivered|cubed|crumbled|"
              r"pur[eé]ed|mashed|julienned|flaked)")
_PREP_VERB2 = (r"(?:(?:very|finely|coarsely|roughly|thinly|freshly|lightly)\s+)*(?:chopped|grated|minced|sliced|torn|medium-diced|diced|shredded|crushed|slivered|cubed|crumbled|"
               r"pur[eé]ed|mashed|julienned|flaked|halved|quartered|broken|pressed|shaved|ground|blended|bottled|packaged|cut)")
PREP_OR_PREP_RE = re.compile(rf"\b({_PREP_VERB})\s+or\s+(?:thinly\s+|finely\s+|coarsely\s+|roughly\s+)?({_PREP_VERB2})\s+(?=[a-zà-ÿ])(?!or\b|and\b|into\b|in\b)", re.I)
LEAVES_FROM_RE = re.compile(r"^(?:(?:small|fresh|finely\s+shredded)\s+)?leaves\s+from\s+(\d+|a\s+few)\s+(?:(?:small|large|medium|inner|fresh)\s+)*"
                            r"(?:(sprigs?|stems?|branch(?:es)?|bunch(?:es)?|stalks?|heads?)\s+(?:of\s+)?((?:fresh\s+)?[a-z][^,(;]*?)|([a-z-]+)\s+(sprigs?|stems?|branch(?:es)?))(?=\s*(?:[,(;]|$))", re.I)
FRESH_OR_DRIED_RE = re.compile(rf"^((?:{NUM})\s+(?:(?:tablespoons?|teaspoons?|cups?|sprigs?)\s+)?(?:(?:finely\s+)?(?:chopped|minced)\s+)?fresh)\s+or\s+"
                               rf"((?:{NUM})\s+(?:(?:tablespoons?|teaspoons?|cups?)\s+)?(?:(?:crumbled|crushed|thawed)\s+)?(dried|dry|frozen))\s+([a-z]+(?:\s+(?:leaves|leaf))?)\b", re.I)
_RUN_WORD = (r"(?:(?:finely|coarsely|roughly|thinly|freshly|very|lightly|mildly|totally|extra)\s+)?(?:drained|shelled|chilled|melted|crushed|chopped|salted|unsalted|roasted|dry-roasted|"
             r"toasted|blanched|cleaned|washed|rinsed|stemmed|moist|plump|light|long|slender|thin|smooth-skinned|unblemished|bone-in|boneless|skinless|skin-on|tail-on|tail-off|raw|cooked|"
             r"cubed|torn|day-old|thin-sliced|canned|imported|dried|fresh|ripe|firm|large|small|medium|whole|well-rinsed|ready-to-cook|unsweetened|plain|cultured|clarified|pitted|"
             r"sliced|peeled|seedless|medium-sweet|[\d¼½¾]+(?:\s*[½¼¾])?-inch(?:-thick)?|cooled)")
ADJECTIVE_RUN_RE = re.compile(rf"((?:\b(?:tablespoons?|teaspoons?|cups?|ounces?|pounds?|grams?|sticks?|cans?|jars?|bottles?|envelopes?|loaf|loaves|bags?)|\d|[{VG}]|\))\s+)"
                              rf"({_RUN_WORD}(?:,?\s+(?:and\s+)?{_RUN_WORD})*),\s+(?=[a-zà-ÿ])(?!and\b|or\b|cut\b|about\b|with\b|preferably\b|such\b|plus\b|for\b|in\b|at\b|to\b)", re.I)
# the second half of "X, plus N ..." that names no food of its own: it is more of X ("5 sprigs parsley, plus 2 tablespoons, chopped")
BARE_SECOND_RE = re.compile(r"(?:(?:more|whole|large|small|fresh|finely|roughly|coarsely|very|loosely|packed|leaves|leaf|sprigs?|stems|chopped|minced|grated|sliced|torn|melted|crushed|peeled|"
                            r"shredded|picked|cold|softened|tender)(?:\s+|$))+", re.I)


def normalize_raw(raw: str) -> str:
    """Spelled-out counts and package sizes, as the page wrote them, into the forms the parser reads:
    'Two (12-ounce; 334 g) pork chops' -> '2 (12-ounce; 334 g) pork chops';
    'One 16-ounce can beans' -> '1 (16-ounce) can beans'; 'Four 5- to 6-ounce each thighs' -> '4 (5- to 6-ounce) thighs';
    'boneless, skinless' / 'bone-in, skin-on' pairs lose their comma so they are not read as 'name, prep'."""
    s = " ".join(raw.replace("\xa0", " ").split())
    s = PREP_OR_PREP_RE.sub(lambda m: ("ground " if m.group(2).lower() == "ground" and m.group(1).lower().endswith("minced") else m.group(1) + " "), s)   # "finely chopped or grated lemon zest"
    s = LEAVES_FROM_RE.sub(lambda m: f"{'3' if m.group(1).lower() == 'a few' else m.group(1)} {m.group(2) or m.group(5)} {m.group(3) or m.group(4)}, leaves only", s)   # "Leaves from 2 sprigs rosemary"
    s = re.sub(r"(\d)⁄(\d)", r"\1/\2", s)                                                                               # "1⁄2 teaspoons": a fraction slash
    s = re.sub(r"\b((?:low|reduced)[- ]fat|non[- ]?fat)\s*\(\s*[12]\s*(?:%|percent)\s*\)\s*", r"\1 ", s, flags=re.I)       # "low-fat (1 percent) milk" (before the dairy rule)
    s = re.sub(r"^([\d½¼¾⅓⅔⅛ /.]+(?:\s*heaping|\s*scant)?\s*[a-z]+)/about\s+([\d½¼¾⅓⅔⅛ /.,]+\s*(?:grams?|kilograms?|ounces?|pounds?|milliliters?|liters?|g|kg|ml))\b\s*",
               r"\1 (\2) ", s, flags=re.I)                                                                                     # "1 tablespoon/about 13 grams light brown sugar"
    s = re.sub(r"(\d+(?:\s*[½¼¾])?)-\s+or\s+(\d+(?:\s*[½¼¾])?)-(ounce|pound|inch)\b", r"\1- to \2-\3", s, flags=re.I)        # "1 6 ½- or 7-ounce can tuna" (before the size rules)
    s = re.sub(r"\b(one|two|three|four|five|six|seven|eight|nine|ten|twelve|fourteen|fifteen|sixteen|twenty|twenty-eight)-(ounce|pound|inch)\b",
               lambda m: f"{['one','two','three','four','five','six','seven','eight','nine','ten'].index(m.group(1).lower()) + 1 if m.group(1).lower() in ['one','two','three','four','five','six','seven','eight','nine','ten'] else {'twelve': 12, 'fourteen': 14, 'fifteen': 15, 'sixteen': 16, 'twenty': 20, 'twenty-eight': 28}[m.group(1).lower()]}-{m.group(2)}", s, flags=re.I)   # "1 six-ounce can"
    s = re.sub(r"\b(one|two|three|four|five|six|seven|eight|nine|ten)-to-(?=\w+-(?:pound|ounce)\b)",
               lambda m: f"{['one','two','three','four','five','six','seven','eight','nine','ten'].index(m.group(1).lower()) + 1}-to-", s, flags=re.I)   # "1 five-to-six-pound duck"
    s = re.sub(r"\bone-(half|third|quarter)\b", lambda m: {"half": "1/2", "third": "1/3", "quarter": "1/4"}[m.group(1).lower()], s, flags=re.I)   # "plus one-half cup"
    s = re.sub(r"^(\d+)\s+(\d+(?:\s*[½¼¾])?)-(?:to-)?(\d+(?:\s*[½¼¾])?)\s*-?\s*(pound|ounce)s?\s+", r"\1 (\2- to \3-\4) ", s, flags=re.I)   # "1 2-2 ½ pound pheasant", "1 1 ½-2 pound steak", "1 2 ½-to-3-pound chicken"
    s = re.sub(r"^(\d+)\s+(\d+)-pound\s+(\d+)-ounce\s+(?=cans?\b|jars?\b|packages?\b|bags?\b)", lambda m: f"{m.group(1)} ({int(m.group(2)) * 16 + int(m.group(3))}-ounce) ", s, flags=re.I)   # "1 1-pound 13-ounce can"
    s = re.sub(r"^(\d+)\s+(cooked|whole|live)\s+(\d+(?:\.\d+)?)-(pound|ounce)\s+", r"\1 (\3-\4) \2 ", s, flags=re.I)   # "2 cooked 1-pound lobsters"
    s = re.sub(r"^(\d+)\s+thick\s+(?=\d)", r"\1 ", s, flags=re.I)                                                     # "1 thick 3-inch cinnamon stick"
    s = re.sub(r"^(\d+)\s+(\d+(?:\.\d+)?)-inch\s+(?:length|piece|chunk)\s+of\s+", r"\1 (\2-inch) piece ", s, flags=re.I)   # "1 2-inch length of raw carrot"
    s = re.sub(r"\b(brick|block|piece|slice|wedge|chunk)\s+or\s+(?:brick|block|piece|slice|wedge|chunk)\s+of\s+", r"\1 ", s, flags=re.I)   # "1 brick or slice of feta"
    s = re.sub(r"([\d½¼¾⅓⅔⅛])-inch-(?:square|long|thick|wide)\b", r"\1-inch", s, flags=re.I)                                        # "1 4-inch-square piece konbu"
    s = re.sub(rf"^(?:about|approximately|roughly|scant|generous|heaping|rounded|a scant|a generous|just over|just under)\s+(?=\d|[{VG}])", "", s, flags=re.I)
    s = re.sub(rf"(?<=[\d/{VG}])\s+(?:scant|heaping|heaped|generous|rounded|level)\s+(?=(?:tablespoons?|teaspoons?|cups?)\b)", " ", s, flags=re.I)
    s = re.sub(rf"^({NUMBER_WORD_RE})\b(?=\s+[\d(a-z])", lambda m: str(NUMBER_WORDS[m.group(1).lower()]), s, flags=re.I)
    s = re.sub(r"^(?:and|to|plus)\s+(?=\d)", "", s, flags=re.I)                           # "and 1 teaspoon Cajun seasoning"
    s = re.sub(rf"^half of ({NUM})\s+", lambda m: f"{fmt_number((parse_number(m.group(1)) or 0) / 2)} ", s, flags=re.I)   # "Half of 1 yellow onion"
    s = re.sub(rf"^({NUM})\s+pounds?,?\s+(?:(?:plus|and)\s+)?({NUM})\s+ounces?\b",               # "1 pound 10.5 ounces", "1 pound plus 2 ounces" -> one weight
               lambda m: f"{(parse_number(m.group(1)) or 0) * 16 + (parse_number(m.group(2)) or 0):g} ounces", s, flags=re.I)
    s = re.sub(r"^(\d+(?:\.\d+)?)(g|kg|ml)\b", r"\1 \2", s)                              # "555g flour" -> "555 g flour"
    s = re.sub(r"\((\d+(?:\.\d+)?)\)\s?(g|kg|ml)\b", r"(\1 \2)", s)                       # "8 tablespoons (113)g butter" -> "(113 g)"
    s = re.sub(r"\b(small|medium|large|big|good|average)[- ]size[d]?\b", r"\1", s, flags=re.I)                   # "1 medium-sized eggplant": a size, not a name
    s = re.sub(r"\b(\w+(?: \w+)?) \(\d[^)]*\) \1\b", r"\1", s)                            # "unsalted butter (113 g) unsalted butter": the name said twice
    s += ")" * max(0, s.count("(") - s.count(")"))                                          # "(about 8 ounces each, ends trimmed" -> a missing closing bracket
    s = re.sub(rf"^({NUM})\s+({PROSE_UNIT})\s+to\s+({NUM})\s+\2\b", r"\1 to \3 \2", s, flags=re.I)   # "1 1/2 teaspoons to 3 teaspoons" -> "1 1/2 to 3 teaspoons"
    s = re.sub(rf"^({NUM})\s+of\s+(?:an?|the)\s+", r"\1 ", s)                              # "1/2 of a jalapeño" -> "1/2 jalapeño"
    s = re.sub(rf"^({NUM})\s*[-–]\s*(inch|ounce|pound)s?\b(?=\s+(?:\([^)]*\)\s*)?(?:knob|piece|block|chunk|slab|stick|strip|segment)\b)",
               lambda m: f"1 ({m.group(1)}-{m.group(2)})", s, flags=re.I)                    # "1/2-inch knob ginger" -> "1 (1/2-inch) knob ginger"
    size = rf"{NUM}(?:\s*-?\s*(?:to|by)\s*{NUM})?"                                            # "5- to 6", "3- by 1", "1 1/2"
    s = re.sub(rf"^(\d+)\s+(?:(?:roughly|about|approximately|nearly)\s+)?((?:whole|large|small|medium)\s+)?({size})\s*[-–]\s*(ounces?|pounds?|inch(?:es)?)\b(?:\s+each)?",
               lambda m: f"{m.group(1)} ({m.group(3)}-{m.group(4)}) {m.group(2) or ''}".rstrip() + " ", s, flags=re.I)
    s = re.sub(rf"^((?:whole\s+)?)({size})\s*[-–]\s*(ounces?|pounds?)\b(?!\s*\))",                  # "12-ounce English cucumber", "1-pound loaf soft Italian"
               lambda m: f"1 ({m.group(2)}-{m.group(3)}) {m.group(1)}".rstrip() + " ", s, flags=re.I)
    s = re.sub(r"\b\d{2,3}%\s*(?=lean|juice|pure|natural)", "", s, flags=re.I)                    # "80% lean ground beef", "100% pineapple juice"
    s = re.sub(r"\s*\[[^\]]*(?:\]|$)", "", s)                                                                 # "dry milk powder [If dairy is a problem for you": a note in brackets
    s = re.sub(r"\s*[—–]\s*(?:for dry hopping[^,]*|\d+\s+minutes?)$", "", s, flags=re.I)                    # "Centennial Hops—60 minutes"
    s = re.sub(r"\b(\w+)-\s+or\s+\w+-(\w+)\b", r"\1-\2", s)                                               # "oil- or salt-packed" -> "oil-packed"
    s = re.sub(r"\b(torn|cubed|diced|crumbled)\s+pieces\s+of\s+", "", s, flags=re.I)                         # "6 cups torn pieces of babka"
    s = FRESH_OR_DRIED_RE.sub(lambda m: f"{m.group(1)} {m.group(4)} or {m.group(2)} {m.group(4)}", s)                       # "1 sprig fresh or ¼ teaspoon dried thyme"
    s = re.sub(r"\bfresh,\s+or\s+(?:canned|frozen|bottled),\s+(?=[a-z])", "fresh ", s, flags=re.I)                          # "½ cup fresh, or canned, chicken broth"
    s = re.sub(r"\b(?:pure\s+or\s+blended)\s+(?=\w+\s+oil\b)", "", s, flags=re.I)
    s = re.sub(r"\b(whole|full-fat)\s+or\s+(?:(?:1|2|one|two)[- ]?(?:percent|%)|light|low-fat)\s+(?=(?:\w+\s+)?(?:milk|yogurt)\b)", r"\1 ", s, flags=re.I)   # "whole or 2 percent milk"
    s = ADJECTIVE_RUN_RE.sub(lambda m: m.group(1) + m.group(2).replace(",", "") + " ", s)                                    # "1 cup drained, crushed canned tomatoes"
    s = re.sub(r"\bred,\s*ripe,?\s+(firm\s+)?(?=[a-z])", lambda m: f"{'firm ' if m.group(1) else ''}ripe ", s, flags=re.I)       # "4 red, ripe, firm tomatoes" -> "firm ripe tomatoes"
    s = re.sub(r"\b(tablespoons?|teaspoons?|cups?|ounces?|pounds?|grams?|pieces?|slices?|strips?|cans?|jars?|\d|\))\s+(dark|unripe|whole|blanched|fine|coarse|dry|red(?!,\s*(?:orange|green|yellow|black|purple|white|rose|hot)\b)|jarred|unbleached|unpeeled|ground|bone-in|boneless|skin-on|skin on|skinless|creamy|crunchy|smooth|full-fat|low-fat|nonfat|reduced-fat|plump|pure|thick-cut|thin-cut|thick cut|unsalted|salted|unsweetened|sweetened|plain|ripe|firm|mild|spicy|lean|crusty|fresh|dried|frozen|canned|good-quality|high-quality|mixed|assorted|unflavored|low-protein|short)\s*,\s+(?=[a-z])", r"\1 \2 ", s, flags=re.I)   # "3 tablespoons creamy, unsweetened peanut butter"
    s = re.sub(r"\bfresh\s+((?:(?:finely|coarsely|roughly)\s+)?(?:chopped|minced))\s+coriander\b(?!\s+(?:seeds?|powder|roots?|leaves))", r"\1 fresh coriander", s, flags=re.I)
    s = re.sub(r"\b((?:bunch(?:es)?|sprigs?|handfuls?|chopped|minced)\s+(?:of\s+)?)coriander\b(?!\s+(?:seeds?|powder|roots?|leaves))", r"\1fresh coriander", s, flags=re.I)    # "2 sprigs coriander": the herb (cilantro), not the ground spice
    s = re.sub(r"\b(?<!ground )(?<!fresh )coriander(?=,\s+(?:(?:finely|coarsely|roughly|freshly)\s+)?(?:chopped|minced|including roots|leaves)\b)", "fresh coriander", s, flags=re.I)
    s = re.sub(r"\s*\*+\s*$", "", s)                                                                                          # "falernum*"
    s = re.sub(r"\s*\([^()]*\([^()]*\)[^()]*\b(?:bags?|packages?|cans?|jars?|containers?|boxes?)\)", "", s, flags=re.I)        # "(two 5.2-ounce (150g) bags)", "(2 (8-ounce) packages)"
    s = re.sub(r"^(?:a\s+few|few|several)\s+(?=(?:dash|dashes|drops?|pinch|pinches|splash|splashes|shakes?|sprigs?|grinds?|leaves)\b)", "3 ", s, flags=re.I)   # "Several dashes hot sauce", "Few shakes salt"
    s = re.sub(r"^(\d+)\s+shakes?\s+", r"\1 dashes ", s, flags=re.I)                                                   # a shake is a dash
    s = re.sub(r"^scant\s+(?=(?:cups?|tablespoons?|teaspoons?)\b)", "1 ", s, flags=re.I)                                   # "Scant cup walnuts"
    s = re.sub(r"\btablepsoons?\b", "tablespoons", s, flags=re.I)                                                         # typos on the page
    s = re.sub(r"\btablepoons?\b", "tablespoons", s, flags=re.I)
    s = re.sub(r"\bteapoons?\b", "teaspoon", s, flags=re.I)
    s = re.sub(r"\bgroundblack\b", "ground black", s, flags=re.I)
    s = re.sub(r"\bredpepper\b", "red pepper", s, flags=re.I)
    s = re.sub(r"^(\d+)\s+spring\s+(rosemary|thyme|sage|mint|parsley)\b", r"\1 sprig \2", s, flags=re.I)
    s = re.sub(r"^(\d+)\s+or\s+(\d+)\s+(?=\D)", r"\1 to \2 ", s)                                                        # "2 or 3 red, ripe tomatoes"
    s = re.sub(r"^(\d+)\s+full\s+(?=(?:cups?|tablespoons?|teaspoons?)\b)", r"\1 ", s, flags=re.I)                          # "1 full cup cilantro"
    # lower-fat dairy is written as the full-fat kind the library (Mealime) uses (the user's rule)
    s = re.sub(r"(?<!evaporated )(?<!condensed )(?<![\w-])(?:(?:low[- ]?fat|reduced[- ]fat|non[- ]?fat|fat[- ]free|part[- ]skim[- ]milk|skim[- ]milk|skim|part[- ]skim|[12]%|[12][- ]percent[- ]fat|[12]-percent)\s+(?:or\s+)?)+(?:plain\s+)?(?:,\s*)?(?:unflavored\s+)?(?:greek\s+)?(?:cow['’]s\s+)?(yogurt|milk|sour cream|cottage cheese|ricotta(?: cheese)?|cream cheese)\b",
               lambda m: {"yogurt": "plain Greek yogurt", "milk": "whole milk"}.get(m.group(1).lower(), m.group(1)), s, flags=re.I)   # (also cottage cheese, ricotta, cream cheese)
    s = re.sub(r"^(?=(?:teaspoons?|tablespoons?|cups?)\s+\S)", "1 ", s, flags=re.I)                                           # "teaspoon tomato paste": the page left out the 1
    s = re.sub(rf"^((?:{NUM})\s+(?:(?:tablespoons?|teaspoons?|cups?|pounds?|ounces?)\s+)?)((?:{PREP_VERBS})\s+or\s+(?:{PREP_VERBS}))\s+(.+)$",
               r"\1\3, \2", s, flags=re.I)                                                                                     # "1 tablespoon slivered or chopped fresh sage"
    s = re.sub(r"^((?:kernels|seeds|stems|shells)\s+(?:from|of)\s+\d+)\s+(?:large|medium|small)\s+or\s+\d+\s+(?:large|medium|small)\s+", r"\1 ", s, flags=re.I)   # "Kernels from 1 large or 2 small ears corn"
    s = re.sub(r"^kernels\s+(?:cut\s+)?(?:from|of)\s+(\d+|an?|one)\s+(?:(?:large|medium|small|cooked)\s+)*ears?\s+(?:of\s+)?(?:(?:fresh|yellow|white|sweet)\s+)*corn\b",
               lambda m: f"{1 if not m.group(1)[0].isdigit() else m.group(1)} ears corn, kernels cut off", s, flags=re.I)   # "Kernels from 4 ears corn", "Kernels from 1 ear of yellow corn"
    s = re.sub(r"^(?:the\s+)?seeds\s+(?:from|of)\s+(\d+|an?|one)\s+(?:(?:large|medium|small)\s+)?(pomegranates?)\b", lambda m: f"{1 if not m.group(1)[0].isdigit() else m.group(1)} {m.group(2)}, seeds removed", s, flags=re.I)   # "Seeds from 1 pomegranate"
    s = re.sub(r"^(shredded\s+|picked\s+)?meat\s+(?:from|of)\s+(\d+|an?|one)\s+([^,]+)",
               lambda m: f"{1 if not m.group(2)[0].isdigit() else m.group(2)} {m.group(3)}, meat {(m.group(1) or 'picked').strip().lower()} from the bone", s, flags=re.I)   # "Shredded meat from 1 smoked ham hock"
    s = re.sub(r"\b([A-Za-z]+)\s+or\s+other\s+(?:[a-z]+\s+){0,3}?(?:chil[ei]|chilli)\s+powder\b", r"\1 chile powder", s, flags=re.I)   # "Kashmiri or other mild red chile powder"
    s = re.sub(r"^shells\s+from\s+([\d½¼¾⅓⅔ ]+\s+pounds?\s+(?:of\s+)?[^,(]*shrimp)\b", r"shrimp shells, from \1", s, flags=re.I)      # "Shells from 3 pounds medium shrimp"
    s = re.sub(r"^(?:trimmed\s+)?stems\s+from\s+(\d+)\s+(bunch(?:es)?|pounds?)\s+(?:of\s+)?([^,(]+)", r"\1 \2 \3, stems only", s, flags=re.I)   # "Stems from 1 bunch dill"
    s = re.sub(r"^(?:an?|1)\s+bouquet\s+garni\s+made\s+(?:with|of)\s+(.+)$", r"1 bouquet garni (\1)", s, flags=re.I)          # "A bouquet garni made with a bay leaf and ..."
    s = re.sub(rf"^((?:{NUM})\s+(?:{PROSE_UNIT}))\s+((?:crumbled\s+)?dried)\s+or\s+((?:{NUM})\s+(?:{PROSE_UNIT}))\s+((?:chopped|minced)\s+)?fresh\s+([a-z]+)\b",
               lambda m: f"{m.group(1)} {m.group(2)} {m.group(5)} or {m.group(3)} {m.group(4) or ''}fresh {m.group(5)}", s, flags=re.I)   # "1 teaspoon dried or 1 tablespoon chopped fresh oregano"
    s = re.sub(rf"^((?:{NUM})\s+(?:{PROSE_UNIT})),\s+or\s+(?:1|one)\s+(?:package|envelope|packet),?\s+", r"\1 ", s, flags=re.I)     # "2 ½ teaspoons, or 1 package, dry yeast"
    s = re.sub(rf"^({NUM})\s+pounds?\s+head\s+(?=[a-z])", r"1 (\1-pound) head ", s, flags=re.I)                               # "1 ½ pound head cauliflower"
    s = re.sub(r"\bmedium-(?:to-)?large(?=\s+heads?\b)", "large", s, flags=re.I)                                                            # "3 medium-large heads"
    s = re.sub(r"\b(?:skin-on\s+or\s+skinless|skinless\s+or\s+skin-on),?\s+(?=[a-z])", "", s, flags=re.I)                       # "boneless, skin-on or skinless salmon fillets": either will do
    s = re.sub(r"\b((?:semisweet|bittersweet)\s+(?:or\s+(?:semisweet|bittersweet)\s+)?chocolate)\s+in\s+(small\s+|large\s+)?pieces\b", lambda m: f"{m.group(1)}, in {m.group(2) or ''}pieces", s, flags=re.I)
    s = re.sub(r"\bsoft,?\s+((?:(?:un)?salted|sweet)\s+)?butter\b", lambda m: f"{m.group(1) or ''}butter, softened", s, flags=re.I)                  # "1 tablespoon soft unsalted butter"
    s = re.sub(r"(?<!or )\bmedium-boiled\s+eggs?\b", "eggs, medium-boiled", s, flags=re.I)
    s = re.sub(r"\bsoaked\s+chia\s+seeds\b", "chia seeds, soaked", s, flags=re.I)
    s = re.sub(r"\bbroccoli\s+stems?\b", "broccoli, stems only", s, flags=re.I)
    s = re.sub(r"\bday-old\s+(?:or\s+stale\s+)?(baguettes?|challah|brioche)\b", r"\1, day-old", s, flags=re.I)
    s = re.sub(r"\bstale\s+((?:country|rustic|crusty)\s+bread)\b", r"\1, stale", s, flags=re.I)
    s = re.sub(r"\b(?:boneless\s+)?butterflied\s+(?:boneless\s+)?leg\s+of\s+lamb\b", "boneless leg of lamb, butterflied", s, flags=re.I)
    s = re.sub(r"\b(?:whole\s+)?(peeled\s+(?:and\s+)?)?roasted\s+chestnuts\b", lambda m: f"chestnuts, roasted{' and peeled' if m.group(1) else ''}", s, flags=re.I)
    s = re.sub(r"^((?:\d+(?:\s+to\s+\d+)?\s+)?)(?:\([^)]*\)\s+)?cucumber\s+slices?\b", lambda m: f"{m.group(1) or '1 '}slices cucumber", s, flags=re.I)   # "2 cucumber slices", "Cucumber slice"
    s = re.sub(r"^(\d+(?:\s+to\s+\d+)?)\s+pairs?\s+(?:of\s+)?(?:(?:large|medium|small)\s+)?shad\s+roe\b", r"\1 shad roe, in pairs", s, flags=re.I)
    s = re.sub(r"(?<!plus )\b((?:all-purpose\s+)?flour)\s+for\s+(dredging|dusting)\b", r"\1, for \2", s, flags=re.I)
    s = re.sub(r"^(\d+)\s+(?:large|medium|small)\s+or\s+[\d½¼¾]+\s+(?:large|medium|small)\s+(?=heads?\b)", r"\1 ", s, flags=re.I)                # "1 small or ½ large head cauliflower"
    s = re.sub(r"\b(large|medium|small)-heads?\s+(?=[a-z])", r"\1 head ", s, flags=re.I)                                                            # "½ medium-head cauliflower"
    s = re.sub(r"^((?!.*\b(?:plus|more|extra|enough)\b)[^,(]*[a-zà-ÿ])\s+for\s+(garnish(?:ing)?|decorat(?:ion|ing)|serving|sprinkling|drizzling|topping)\b", r"\1, for \2", s, flags=re.I)   # "Chopped pecans for decoration"
    s = re.sub(r"^lots\s+of\s+", "", s, flags=re.I)                                                                            # "Lots of freshly ground black pepper"
    s = re.sub(r"^(\d+(?:\s+to\s+\d+)?)\s+(?:very\s+)?(thin|thick)\s+(slices?)\s+(?:of\s+)?(?!veal\b|rump\b|country ham\b)([^,(]+)", lambda m: f"{m.group(1)} {m.group(3)} {m.group(4).strip()}, cut {m.group(2).lower()}", s, flags=re.I)   # "12 thin slices baguette"
    s = re.sub(r"\bcourse\s+(?=(?:sea\s+|kosher\s+)?salt\b)", "coarse ", s, flags=re.I)                                   # "Course salt": a typo
    s = re.sub(r"\bmillil[ei]ters?\b", "milliliter", s, flags=re.I)
    s = re.sub(r"^(\d+)\s+(\d+)[- ]?(milliliter|ml|liter)\s+(bottles?|cans?|jars?)\b", r"\1 (\2 \3) \4", s, flags=re.I)   # "2 750-milliliter bottles light dessert wine"
    s = re.sub(rf"^((?:{NUM})\s+(?:cups?|tablespoons?|teaspoons?))\s+(\S.*?)\s+less\s+((?:{NUM})\s+(?:cups?|tablespoons?|teaspoons?))\b", r"\1 minus \3 \2", s, flags=re.I)   # "⅔ cup sugar less 1 tablespoon" -> "⅔ cup minus 1 tablespoon sugar"
    s = re.sub(r"^(\d+)\s+(\d+)[- ]?to[- ](\d+)[- ]pounds?\s+", r"\1 (\2- to \3-pound) ", s, flags=re.I)              # "1 17-to-20-pound ready-to-cook turkey"
    s = re.sub(r"^(?:pie\s+)?pastry\s+(?:dough\s+)?for\s+(?:an?\s+|one\s+)?(.+)$", r"1 pie dough, for \1", s, flags=re.I)   # "Pastry for a one-crust 10-inch pie"
    s = re.sub(r"\bpepp+er\b", "pepper", s, flags=re.I)
    s = re.sub(r"\bto aste\b", "to taste", s, flags=re.I)
    s = re.sub(rf"^((?:{NUM})(?:\s+(?:tablespoons?|teaspoons?|cups?|slices?|pounds?|ounces?))?)\s+or\s+(?:less|more)\b", r"\1", s, flags=re.I)   # "2 tablespoons or less whole milk"
    s = re.sub(rf"^({NUM})[\s-]+(ounces?|pounds?)\s+(cans?|jars?|packages?|bags?|boxes?)\b", r"1 (\1-\2) \3", s, flags=re.I)   # "14 ½ ounce can diced tomatoes"
    s = re.sub(r"\b(?:grated\s+)?rind\s+(?=(?:of|from)\s+(?:\d+|an?|one|two|½)\s+(?:lemons?|limes?|oranges?)\b)", "zest ", s, flags=re.I)   # "grated rind of one orange"
    s = re.sub(r"^(\d+)\s+and\s+(?=[½¼¾⅓⅔⅛⅜⅝⅞]|\d+/\d+)", r"\1 ", s)                                                    # "3 and ½ ounces"
    s = re.sub(r"^(\S+)\s+(?:(?:lightly|loosely|firmly|tightly|well)\s+)?packed\s+(?=(?:cups?|tablespoons?|teaspoons?)\b)", r"\1 ", s, flags=re.I)   # "1 lightly packed cup"
    s = re.sub(rf"^(?:the\s+)?(?:seeds|scrapings)\s+(?:scraped\s+)?(?:from|of)\s+(\d+|[{VG}]|an?|one)\s+(?:split\s+)?(vanilla\s+beans?)\b", r"\1 \2, seeds scraped", s, flags=re.I)   # "Seeds from 1 split vanilla bean", "Scrapings from ½ vanilla bean"
    s = re.sub(r"(?<![,(])(?<!\bor)\s+(to taste|if desired)\b", r", \1", s, flags=re.I)                                             # "Salt to taste if desired"
    s = re.sub(r"^a\s+couple\s+(?:of\s+)?", "2 ", s, flags=re.I)
    s = re.sub(r"^(\d+|an?|one)\s+(limes?|lemons?|oranges?)\s+yields?\s+(?:fresh\s+)?(?:lime\s+|lemon\s+|orange\s+)?juice\b", r"juice of \1 \2", s, flags=re.I)   # "1 lime yields fresh lime juice, to taste"
    s = re.sub(r"^a\s+half\s+dozen\s+", "6 ", s, flags=re.I)                                                              # "A half dozen dried red whole chiles"
    s = re.sub(r"^quick\s+and\s+easy\s+", "", s, flags=re.I)                                                              # "Quick and easy Italian-American red sauce"
    s = re.sub(r"^for\s+the\s+[^:]{1,40}:\s*", "", s, flags=re.I)                                                          # "For the Glaze:One 10-ounce can ..."
    s = re.sub(r"^(\d+(?:\.\d+)?)\s*grams?\s*/\s*(?:about\s+)?([\d./ ¼½¾⅓⅔⅛]+\s*(?:ounces?|oz|pounds?|lbs?|cups?))\s+", r"\1 g (\2) ", s, flags=re.I)              # "100 grams/3 1/2 ounces kosher salt"
    s = re.sub(r"(?<![\w.])(\d+(?:\.\d+)?)(ml|kg|g|oz|lbs?|teaspoons?|tablespoons?|cups?)\b", r"\1 \2", s, flags=re.I)                 # "750ml bottle", "28gDutch cocoa", "2teaspoons"
    s = re.sub(r"(\d)[–-]fluid\s+ounces?\b", r"\1 fl oz", s, flags=re.I)
    s = re.sub(r"^(one|two|three|four|\d+)\s+(\d+(?:\.\d+)?)\s*(ml|l|fl\s*oz|oz)\s+(bottles?|cans?|jars?|packages?|bags?)\b", r"\1 (\2 \3) \4", s, flags=re.I)   # "1 750ml bottle red wine" -> "1 (750 ml) bottle red wine"                                                  # "8–fluid ounce bottles"
    s = re.sub(r"^\d+[”\"]\s+by\s+\d+[”\"]\s+", "", s)                                                                        # '1” by 3” strips orange peel'
    s = re.sub(r"^(?:shy|up\s+to|at\s+least|a\s+total\s+of)\s+", "", s, flags=re.I)                                         # "Shy 3/4 teaspoon", "Up to 2 tablespoons"
    s = re.sub(r"^\d+(?:-\d+)?[- ]proof\s+", "", s, flags=re.I)                                                              # "80-proof vodka"
    s = re.sub(r"^(?:[5-9]\d|100)(?:-\d+)?\s?%\s+", "", s)                                                                  # "100% cranberry juice", "68-71% dark chocolate"
    s = re.sub(r"^(?:\d{2}/\d{2}|\d:\d|U-?\d+)\s+(?=[a-z])", "", s, flags=re.I)                                             # "80/20 ground beef", "2:1 simple syrup", "U-10 scallops"
    s = re.sub(r"\s*:\s*(?:for\s+table\s+salt|use\s+half\s+as\s+much)\b.*$", "", s, flags=re.I)                              # "kosher salt: for table salt use half as much"
    s = re.sub(r":\s+[^:]*\b(?:good\s+choices?|a\s+good\s+choice)\s*$", "", s, flags=re.I)                                   # "Demerara rum: Lemon Hart is a good choice"
    s = re.sub(r"\s+-\s+\d+\s+minutes?$", "", s, flags=re.I)                                                                  # "Saaz hops - 90 minutes"
    s = re.sub(r"^half\s+(?:of\s+)?an?\s+(?=[a-z])", "1/2 ", s, flags=re.I)                                                 # "Half a large cucumber", "Half an onion"
    s = re.sub(r"\b((?:to\s+)?\d+\s+(?:(?:fresh|large|small|medium|ripe)\s+)?(?:tart|crisp|juicy|tender|young|sweet|sour)),\s+(?=[a-z])", r"\1 ", s, flags=re.I)   # "3 to 4 fresh tart, crisp apples"
    s = re.sub(r"^half\s+(?:an?\s+)?(?=(?:pound|cup|ounce|teaspoon|tablespoon|quart|pint|gallon)s?\b)", "1/2 ", s, flags=re.I)   # "Half pound dry elbow macaroni"
    s = re.sub(r"^quarter\s+of\s+1\s+", "1/4 ", s, flags=re.I)                                                            # "Quarter of 1 Spanish onion"
    s = re.sub(r"\b(?:nickel|thumb|quarter|golf[- ]ball|walnut|egg|fist)-size[d]?\s+", "", s, flags=re.I)                       # "10 nickel-sized slices ginger"
    s = re.sub(r"\bvery\s+(?=(?:large|small|big)\b)", "", s, flags=re.I)                                                    # "1 very large shallot"
    s = re.sub(r"\s*;\s*(?:for\s+table\s+salt|use\s+half\s+as\s+much)\b.*$", "", s, flags=re.I)                            # "kosher salt; for table salt, use half as much"
    s = re.sub(rf"^({NUM})\s+(?:additional|extra)\s+(?=(?:tablespoons?|teaspoons?|cups?)\b)", r"\1 ", s, flags=re.I)         # "1 additional tablespoon for pan"
    s = re.sub(r"^(\d+)\s+(large|medium|small)\s+pound\s+(?=[a-z])", r"\1 \2 ", s, flags=re.I)             # "1 large pound butternut squash": a typo for "1 large butternut squash"
    s = re.sub(r"\bfresh or frozen(?: and thawed)?\b", "fresh", s, flags=re.I)                                    # either is fine: no alternative
    s = re.sub(r"(?<![\w.])\.(?=\d)", "0.", s)                                                              # ".4 ounces kosher salt", "1 (.25-ounce) package", "(.5 ounces, about 1 tbsp)"
    s = re.sub(r"\b(black|white|green|red|pink|yellow|brown|golden)\s+or\s+([a-z]+(?: [a-z]+)?)\s+(pepper|peppercorns|olives|plums|grapes|raisins|currants|figs|lentils)\b",
               r"\1 \3 or \2 \3", s, flags=re.I)                                                         # "black or white pepper" -> "black pepper or white pepper"
    s = re.sub(r"\b(cans?|bottles?)\s+or\s+(?:cans?|bottles?)\b", r"\1", s, flags=re.I)           # "1 (12 ounce) can or bottle beer": the first container
    s = re.sub(r",?\s+or\s+to\s+taste\b", "", s, flags=re.I)                                       # "1 teaspoon wasabi, or to taste"
    s = re.sub(r"\bor\s+(?:(?:a|an)\s+)?(pinch|dash|splash)\s+of\s+", r"or 1 \1 ", s, flags=re.I)   # "paprika or a pinch of cayenne": an alternative with its own amount
    s = re.sub(rf"\b({PRODUCT_ATTRIBUTES}),\s+(?=(?:{PRODUCT_ATTRIBUTES})\b)", r"\1 ", s, flags=re.I)
    s = re.sub(r"\btablesspoons?\b", "tablespoon", s, flags=re.I)                                                         # more typos on the page
    s = re.sub(r"\bflower-?\s*ettes\b|\bflowerettes\b", "florets", s, flags=re.I)
    s = re.sub(r"^(\d+)\s+1-2\s+to\s+", r"\1 1/2 to ", s)                                                                  # "1 1-2 to 2 tablespoons" (a lost slash)
    s = re.sub(r"\bbranch(es)?\s+(?:of\s+)?celery\b", lambda m: "stalks celery" if m.group(1) else "stalk celery", s, flags=re.I)   # "1 branch celery"
    s = re.sub(r"\bhoney\s+nut\b(?=\s+(?:or\s+\w+\s+)?squash\b)", "honeynut", s, flags=re.I)                                 # "honey nut or butternut squash"
    s = re.sub(r"\b(?:a\s+)?mix\s+of\s+(?=[a-z])", "mixed ", s, flags=re.I)                                                  # "1 pound mix of mushrooms"
    s = re.sub(r"\bloosely\s+packed\s+(?=[a-z])", "", s, flags=re.I)                                                         # "loosely packed saffron stems"
    s = re.sub(rf"(?<!\S)(?:[\d/{VG}][\d/{VG} ]*-inch|bite-size[d]?)\s+(?:pieces|chunks|cubes)\s+(?:of\s+)?(?=[a-z])", "", s, flags=re.I)       # "2 cups chopped, ½-inch pieces of fresh pineapple"
    s = re.sub(rf"^({NUM})\s+({PROSE_UNIT}),\s+plus\s+({NUM})\s+({PROSE_UNIT}),?\s+", r"\1 \2 plus \3 \4 ", s, flags=re.I)   # "1 teaspoon, plus 3 tablespoons, butter"
    s = re.sub(r"\b([a-z]+)\s+plus\s+\1\s+(?=for\s)", r"\1, plus more ", s, flags=re.I)                                     # "1 cup flour plus flour for dusting"
    s = re.sub(rf"^enough\s+(.+?)\s+to\s+yield\s+((?:{NUM})\s+(?:{PROSE_UNIT}))\s*(.*)$",
               lambda m: f"{m.group(2)} {m.group(1)}" + (f", {m.group(3)}" if m.group(3) else ""), s, flags=re.I)               # "Enough fresh ginger to yield 1 tablespoon coarsely grated"
    s = re.sub(rf"\s+to\s+yield\s+(?:about\s+)?(?:{NUM})\s+(?:{PROSE_UNIT})\b\s*([a-z]+)?", lambda m: f", {m.group(1)}" if m.group(1) else "", s, flags=re.I)   # "1 small red onion to yield 2 tablespoons minced"
    s = re.sub(r"(\w):\s+(?=\d+\s+\w+(?:ed|ly)\b)", r"\1, ", s)                                                              # "7 garlic cloves: 4 smashed, 3 thinly sliced"
    s = re.sub(r"^(\d+)\s+each\s+((?:[a-z]+,\s+)+[a-z]+,?\s+and\s+[a-z]+)\s+([^,(]+)",                                       # "1 each red, green and yellow bell peppers"
               lambda m: f"{int(m.group(1)) * len(re.split(r',\s*(?:and\s+)?|\s+and\s+', m.group(2)))} {m.group(3).strip()}, {m.group(2)}", s, flags=re.I)
    s = re.sub(r"^an?\s+([\d/½¼¾]+)-inch\s+(piece|length|chunk)\s+(?:of\s+)?", r"1 (\1-inch) \2 ", s, flags=re.I)      # "A 1-inch piece vanilla bean"
    s = re.sub(rf"^(\d+)\s+to\s+({NUMBER_WORD_RE})\b", lambda m: f"{m.group(1)} to {NUMBER_WORDS[m.group(2).lower()]}", s, flags=re.I)   # "4 to six 6-ounce hake fillets"
    s = re.sub(r"\b(cups?|tablespoons?|teaspoons?)\s+\1\b", r"\1", s, flags=re.I)                                              # "⅓ cup cup stock"
    s = re.sub(r"(?<![\d/.])([1-9])([13])/([248])\b", r"\1 \2/\3", s)                                                         # "11/2 pounds": a lost space
    s = re.sub(r"^1-(\d+(?:\s*[½¼¾])?)-(ounce|pound)\s+(?=cans?|jars?|packages?|bags?|boxes?)", r"1 (\1-\2) ", s, flags=re.I)   # "1-14 ½-ounce can"
    s = re.sub(r"^(\d+\s+to\s+\d+)\s+(\d+(?:\.\d+)?)-(ounce|pound)\s+", r"\1 (\2-\3) ", s, flags=re.I)                     # "4 to 6 6-ounce hake fillets"
    s = re.sub(r"^(\d+\s+(?:small|medium|large)\s+[a-z]+)\s+(?:about\s+)?[\d½¼¾⅓⅔⅛][\d½¼¾⅓⅔⅛/ ]*\s*(?:pounds?|ounces?|lbs?)\b,?\s*",
               r"\1, ", s, flags=re.I)                                                                                       # "1 large eggplant 1 ½ pounds cut into chunks"
    s = re.sub(r"^(\d+)\s+sticks?,?\s+plus\s+(\d+)\s+tablespoons?\b,?",lambda m: f"{int(m.group(1)) * 8 + int(m.group(2))} tablespoons", s, flags=re.I)   # "1 stick plus 1 tablespoon butter"
    s = re.sub(r"^(?:a\s+few|few|several)\s+(?=(?:\S+\s+){1,2}sprigs\b)", "3 ", s, flags=re.I)                                   # "Several large thyme sprigs"
    s = re.sub(r"^leaves\s+(?:picked\s+)?(?:from|of)\s+(\d+|an?|one)\s+((?:small|medium|large)\s+)?bunch(?:es)?\s+(?:of\s+)?([^,]+)",
               lambda m: f"{1 if not m.group(1)[0].isdigit() else m.group(1)} {m.group(2) or ''}bunch {m.group(3)}, leaves picked", s, flags=re.I)   # "Leaves of 1 small bunch parsley"
    s = re.sub(r"\b(?:passed|pushed|put|run)\s+through\s+a\s+garlic\s+press\b", "pressed", s, flags=re.I)                  # "garlic, passed through a garlic press"
    s = re.sub(r"\bbutter\s+milk\b", "buttermilk", s, flags=re.I)
    s = re.sub(r"\bbranch(es)?\s+(?:of\s+)?broccoli\b", lambda m: "heads broccoli" if m.group(1) else "head broccoli", s, flags=re.I)
    s = re.sub(rf"^((?:{NUM})\s+(?:{PROSE_UNIT}))\s*,\s*approximately\s*,\s*", r"\1 ", s, flags=re.I)                       # "¾ pound, approximately, bitter greens"
    s = re.sub(r",\s*approximately\s*(?=,|$)", "", s, flags=re.I)                                                             # "4 tablespoons butter, approximately, plus butter for greasing"
    s = re.sub(r"\s+if\s+(?:necessary|needed)\b", "", s, flags=re.I)                                                         # "Salt if needed"
    s = re.sub(r"\s*--\s*or\b.*$", "", s, flags=re.I)                                                                         # "(advieh; see note) -- or ½ teaspoon cumin,"
    s = re.sub(r"\s+to\s+sprinkle\s+(?:on|over)\b.*$", ", for sprinkling", s, flags=re.I)                                    # "Sesame seeds to sprinkle on top of pie"
    s = re.sub(r"\bextra[- ]virgin\s+olive\b(?!\s+oil)", "extra virgin olive oil", s, flags=re.I)                           # "⅓ cup extra virgin olive, plus more"
    s = re.sub(r"(?<=[a-z])\s+(\d+(?:\.\d+)?)\s+grams?\b(?=,|$)", r" (\1 g)", s, flags=re.I)                              # "1 ½ cups all-purpose flour 182 grams, more"
    s = re.sub(r"\b(?:[5-9]\d|100)(?:\s*(?:to|-)\s*(?:[5-9]\d|100))?\s*(?:%|percent)\s+(?=(?:dark|bittersweet|semisweet|milk)\b)", "", s, flags=re.I)     # "4 ounces (115 g) 70 percent dark chocolate"
    s = re.sub(rf"^((?:{NUM})\s+(?:{PROSE_UNIT}))\s+plus\s+a\s+pinch\s+(?:of\s+)?", r"\1 ", s, flags=re.I)                # "1 tablespoon plus a pinch of granulated sugar"
    s = re.sub(r"\s+from\s+young\s+lamb\b", "", s, flags=re.I)                                                             # "4 lamb shanks from young lamb"
    s = re.sub(r"^in\s+(?:summer|winter|spring|fall|autumn)\s*:\s*", "", s, flags=re.I)                                    # "In summer: 1 pound ripe tomatoes"
    s = re.sub(r"\s*\((?:about\s+)?[^()]*\([^()]*\)\s*total\)", "", s, flags=re.I)                                       # "(about 2 ½ pounds (1.1 kg) total)"
    s = re.sub(r"\)\s*/\s*\d+\s+(?:large\s+|medium\s+)?(?=[a-z])", ") ", s, flags=re.I)                                    # "1 ½ cups (350 g)/11 large egg whites"
    s = re.sub(rf"^((?:{NUM})\s+(?:{PROSE_UNIT}))\s+and\s+((?:{NUM})\s+(?:{PROSE_UNIT}))\b", r"\1 plus \2", s, flags=re.I)     # "½ cup and 1 tablespoon sake"
    s = re.sub(rf"^((?:{NUM})\s+(?:{PROSE_UNIT}))\s+([a-z][a-z ]*?)\s+plus\s+((?:{NUM})\s+(?:{PROSE_UNIT}))\b,?\s*", lambda m: f"{m.group(1)} plus {m.group(3)} {m.group(2)}, ", s, flags=re.I).rstrip(", ")   # "2 cups sugar plus 3 tablespoons"
    s = re.sub(r"(?<!,)\s+stuck\s+with\s+", ", stuck with ", s, flags=re.I)                                                       # "1 small onion stuck with 2 cloves"
    s = re.sub(r"(?<!,)\s+from\s+(?:the\s+)?middle\s+of\s+(?:the\s+)?loaf\b", ", from the middle of the loaf", s, flags=re.I)      # "challah bread from middle of loaf"
    s = re.sub(r"\s+from\s+(?:a\s+)?(?:jar|bag|can|package)(?:\s+or\s+(?:jar|bag|can|package))?\b", "", s, flags=re.I)     # "sauerkraut from jar or bag"
    s = re.sub(r",\s+or\s+use\s+(?=[\d½¼¾⅓⅔⅛])", " or ", s, flags=re.I)                                                               # "unsalted butter, or use ¼ cup grapeseed oil"
    s = re.sub(r"\)\s+grams?\s+(?=[a-z])", ") ", s, flags=re.I)                                                              # "1 cup (180 g) grams granulated sugar"
    s = re.sub(r"\bchopped(?=fresh\b)", "chopped ", s, flags=re.I)                                                           # "finely choppedfresh ginger"
    s = re.sub(r"^dash\s+or\s+two\s+", "2 dashes ", s, flags=re.I)                                                          # "Dash or two grapefruit bitters"
    s = re.sub(r"\bheavy\s+(?=dash)", "", s, flags=re.I)                                                                     # "3 to 5 heavy dashes Worcestershire"
    s = re.sub(r"^(\d+)\s+half-inch\s+(?=piece|slice|chunk)", r"\1 (½-inch) ", s, flags=re.I)                               # "1 half-inch piece ginger"
    s = re.sub(r"^(\d+)\s+inch-long\s+(?=piece|slice|chunk)", r"\1 (1-inch) ", s, flags=re.I)                               # "1 inch-long piece vanilla bean"
    s = re.sub(r"^a\s+(?:short|small)\s+piece\s+(?:of\s+)?", "1 piece ", s, flags=re.I)                                      # "A short piece of cinnamon stick"
    s = re.sub(r"^(?:a\s+few|\d+)\s+pinch(?:es)?\s+to\s+(?=[\d½¼¾⅓⅔⅛])", "", s, flags=re.I)                                                           # "A few pinches to ½ teaspoon saffron"
    s = re.sub(r"^(?:a\s+few|few|several)\s+branch(?:es)?\s+(?:of\s+)?", "3 sprigs ", s, flags=re.I)                         # "Several branches of fresh thyme"
    s = re.sub(r"\bbranch(?:es)?\s+(?:of\s+)?(?=(?:fresh\s+)?(?:flat-leaf\s+|italian\s+)?(?:parsley|thyme|dill|rosemary|sage|tarragon|oregano|mint|basil|cilantro)\b)", "sprigs ", s, flags=re.I)   # "8 branches flat-leaf parsley"
    s = re.sub(r"(?<!,)(?<!\bcut)\s+in\s+([\d½¼¾⅓⅔/ ]+-inch)\s+(rings|slices|pieces|dice|cubes)\b", r", cut in \1 \2", s, flags=re.I)  # "1 white onion in ½-inch rings"
    s = re.sub(r",\s*home-?made\s+or\s+[^,]*?\b(?:canned|store-bought)(?=,|$)", "", s, flags=re.I)                          # "chicken broth, homemade or low-sodium canned"
    s = re.sub(r"\bhome-?made\s+or\s+(?:(?:low-?\s*sodium|canned|store-bought)\s+)*", "", s, flags=re.I)                    # "homemade or low- sodium chicken stock"
    s = re.sub(r"^florets\s+(?:from|of)\s+(\d+|an?|one)\s+((?:small|medium|large)\s+)?heads?\s+(?:of\s+)?([^,]+)",
               lambda m: f"{1 if not m.group(1)[0].isdigit() else m.group(1)} {m.group(2) or ''}head {m.group(3)}, cut into florets", s, flags=re.I)   # "Florets of 1 large head cauliflower"
    s = re.sub(r"^meat\s+(?:from|of)\s+(\d+|an?|one)\s+([^,]+)", lambda m: f"{1 if not m.group(1)[0].isdigit() else m.group(1)} {m.group(2)}, meat picked", s, flags=re.I)   # "Meat from 1 cooked lobster"
    s = re.sub(r",\s*(?:although|though)\s+[^,]*$", "", s, flags=re.I)                                                    # "wild mushrooms, preferably porcini, although cultivated mushrooms may be used"
    s = re.sub(r"(?<![\d/.])00\s+flour\b", "tipo 00 flour", s, flags=re.I)                                                 # "12 ounces 00 flour"
    s = re.sub(r"\btablesooons?\b", "tablespoon", s, flags=re.I)                                                             # typos on the page
    s = re.sub(r"\begg\s+yokes\b", "egg yolks", s, flags=re.I)
    s = re.sub(r"\bwhitewine\b", "white wine", s, flags=re.I)
    s = re.sub(rf"^((?:{NUM})\s+(?:ounces?|cups?))/(?:\d+\s+(?:(?:small|medium|large)\s+)?bunch(?:es)?\s+|\d+\s+(?=[a-z]))", r"\1 ", s, flags=re.I)   # "5 ounces/1 medium bunch baby kale", "2 cups/247 confectioner’s sugar"
    s = re.sub(r"\bplus\s+a\s+little\s+more\b", "plus more", s, flags=re.I)                                                   # "1 ¾ cups flour, plus a little more if batter is too thin"
    s = re.sub(rf"^((?:{NUM})\s+(?:cups?|tablespoons?))\s+([\d½¼¾⅓⅔⅛/]+)-inch-diced\s+([^,]+)", r"\1 \3, cut in \2-inch dice", s, flags=re.I)   # "1 cup ½-inch-diced carrots"
    s = re.sub(r"^(\d+)\s+shy\s+(?=cups?\b)", r"\1 ", s, flags=re.I)                                                         # "1 shy cup mayonnaise"
    s = re.sub(r"^(\d+)\*\s+", r"\1 ", s)                                                                                 # "2* pounds small artichokes"
    return s


def split_plus_clause(raw: str) -> list[str]:
    """'1 chipotle chile, chopped, plus 1 tablespoon adobo sauce' -> two lines. A 'plus' that only adds more of the
    same ingredient ('1 whole bun, plus 1 bottom bun'; 'plus more to taste') stays one line."""
    m = next((x for x in PLUS_AMOUNT_RE.finditer(raw) if raw[:x.start()].count("(") <= raw[:x.start()].count(")")), None)   # not inside brackets
    if not m:
        return [raw]
    before, after = raw[:m.start()].strip(), raw[m.end():].strip()
    if re.fullmatch(r"\d+\s+sticks?", before, re.I):          # "1 stick plus 1 tablespoon butter": one amount (normalize_raw)
        return [raw]
    first, second = parse_line(before), parse_line(after)
    if not first.name:                                      # "2 tablespoons plus 1 teaspoon cornstarch": one amount, not two lines
        return [raw]
    words_first = set(re.findall(r"[a-z]+", first.name.lower()))
    words_second = re.findall(r"[a-z]+", second.name.lower())
    if not second.name or second.name.lower() in ("divided", "more", "extra") or re.match(r"(?:and\s+)?more\b|(?:an?\s+)?(?:pinch|dash|splash|little)$|(?:an?\s+)?(?:little|bit|touch|tad)\s+(?:more|extra)\b", second.name.lower()) or re.match(r"(?:for|to|if|as|so)\b", second.name.lower()):   # "sugar, plus a pinch": one line
        return [raw]
    if second.name and second.name.lower() in ("whites", "white", "yolks", "yolk") and re.search(r"\beggs?\b", first.name, re.I):
        return [before, re.sub(r"\b(whites?|yolks?)\b", r"egg \1", after, count=1, flags=re.I)]             # "3 eggs, separated, plus 3 whites"
    if second.name and BARE_SECOND_RE.fullmatch(second.name):
        base = re.sub(rf"^{_PREP_VERB}\s+", "", re.sub(r"\s+(?:leaves|sprigs?)$", "", first.name, flags=re.I), flags=re.I)
        head = re.sub(r",\s*(?=" + re.escape(second.name) + r")", " ", after, count=1)
        more = re.sub(r"\b" + re.escape(second.name) + r"\b", lambda m: re.sub(r"\s+leaves$", "", m.group(0)) + " " + base, head, count=1)
        if more != head:
            return [before, more]
    if words_second and words_second[-1] in words_first and not FRUIT_SOURCE_RE.match(second.name):
        return [raw]
    return [before, after]


@dataclass
class Line:
    raw: str
    amount: float | None = None
    amount_hi: float | None = None
    unit: str | None = None
    parens: list = field(default_factory=list)        # bracket texts that follow the amount, in order
    trailing: list = field(default_factory=list)      # bracket texts after the name starts ("(about 1 cup)", "(1 pound)")
    alts: list = field(default_factory=list)          # alternatives that carry their own amount ("or four 8-ounce bone-in thighs")
    extra: str = ""                                   # a trailing part of the amount: "minus 1 teaspoon", "plus 1 tablespoon"
    fixed_us: str | None = None                       # a quantity written by hand (external_line_overrides.csv)
    fixed_metric: str | None = None
    tail: list = field(default_factory=list)          # size / count words ("medium", "cloves")
    name: str = ""                                    # clean name, no prep
    prep: str | None = None
    link: str | None = None                           # the page's link on this line (NYT: another recipe, "Harissa sauce (see recipe)")


def _is_prefix_word(tok: str) -> bool:
    bare = tok.strip(".,;:").lower()
    return bare in ADVERB_OR_PREP_WORDS or bare.endswith("ly")


def parse_line(raw: str) -> Line:
    s = normalize_raw(raw)
    line = Line(raw=s)
    pinch = A_PINCH_RE.match(s)
    if pinch:
        line.amount, line.tail = 1.0, [w.lower() for w in (pinch.group(1), pinch.group(2)) if w]
        s = s[pinch.end():]
        tokens = TOKEN_RE.findall(s)
        i = 0
    else:
        extras = []                                         # "1/4 cup minus 1 teaspoon (55 g) milk", "¾ cup (5 ¼ ounces) plus 1 tablespoon sugar",
        while True:                                         # "1/2 cup plus 3 tablespoons plus 1 teaspoon flour": every part is kept
            minus = re.match(rf"^{NUM}\s+(?:{PROSE_UNIT})(?:\s*\([^()]*\))?\s+(?P<extra>(?P<op>minus|plus)\s+(?P<n>{NUM})\s+(?P<u>{PROSE_UNIT}))\b", s, re.I)
            if not minus:
                break
            s = s[:minus.start("extra")] + s[minus.end("extra"):]
            n = parse_number(minus["n"])
            unit = _canon_prose_unit(minus["u"])
            unit = "cups" if unit == "cup" and (n or 0) > 1.01 else unit      # "2 tablespoons plus 3 cups water"
            extras.append(f"{minus['op'].lower()} {fmt_number(n) if n is not None else minus['n']} {unit}")
        line.extra = " ".join(extras)
        m = AMOUNT_RE.match(s)
        tokens = TOKEN_RE.findall(s[m.end():] if m else s)
        i = 0
        if m:
            line.amount = parse_number(m.group("a"))
            line.amount_hi = parse_number(m.group("b")) if m.group("b") else None
    prefix: list[str] = []
    if line.amount is not None:
        while i < len(tokens):
            tok = tokens[i]
            bare = tok.strip(".,;:").lower()
            if tok.startswith("("):
                line.parens.append(tok[1:-1].strip()); i += 1; continue
            if bare == "of" and (line.unit or line.tail):
                i += 1; continue
            if bare in ("fluid", "fl") and i + 1 < len(tokens) and tokens[i + 1].strip(".,;:").lower() in ("ounce", "ounces", "oz"):
                line.unit = "fl oz"; i += 2; continue
            if line.unit is None and not line.tail and bare in UNIT_MAP:
                line.unit = UNIT_MAP[bare]; i += 1; continue
            if bare in SIZE_WORDS and line.unit:
                break                                               # "1 pound large shrimp": with a weight the size stays in the text and becomes prep (below)
            if bare in SIZE_WORDS:
                line.tail.append(bare); i += 1
                while i + 1 < len(tokens) and tokens[i].lower() in ("or", "to") and tokens[i + 1].strip(".,;:").lower() in SIZE_WORDS:
                    i += 2                                          # "3 large or medium eggs", "8-10 medium to large radishes": the first size is kept
                continue
            if bare == "whole" and i + 1 < len(tokens) and tokens[i + 1].strip(".,;:").lower() in COUNT_FORMS:
                line.tail.append(bare); i += 1; continue
            if bare in COUNT_FORMS and line.unit not in ("lb", "oz", "g", "kg") and any(not t.startswith("(") for t in tokens[i + 1:]) and not tok.endswith(","):     # (not after a weight: "1 pound strip steak")    # "24 whole cloves, divided": cloves IS the name; so is the last word before only brackets ("2 whole cloves (1 g)")
                line.tail.append(bare); i += 1; continue
            j = i
            while j < len(tokens) and j - i < 3 and _is_prefix_word(tokens[j]):
                j += 1
            if j > i and j < len(tokens) and tokens[j].strip(".,;:").lower() in (SIZE_WORDS | set(UNIT_MAP) | set(COUNT_FORMS)):
                prefix += tokens[i:j]; i = j; continue
            break
    if line.unit == "oz":                                   # "1 3/4 ounces (50 ml)": the figure in ml says it's a volume
        author = _author_metric_for(line)
        if author and author[1] in ("ml", "l"):
            line.unit = "fl oz"
    # brackets after the name ("(about 1 cup)", "(~80 g)", "(see note)") are approximations or cross-references:
    # they are not carried into the name or the prep
    line.trailing = [t[1:-1].strip() for t in tokens[i:] if t.startswith("(")]
    text = " ".join(prefix + [t for t in tokens[i:] if not t.startswith("(")])
    text = re.sub(r"^[\s.,;:)\]]+", "", text)
    text = re.sub(r"^(?:about\s+)?(?:of\s+)?your\s+(?:favou?rite|preferred)\s+", "", text, flags=re.I)
    text = re.sub(r"^each\s+", "", text, flags=re.I)
    text = re.sub(r"^\d+(?:[/.]\d+)?[- ]inch\s+", "", text, flags=re.I)                                        # "1/4-inch diced butternut squash"                                                     # "2 teaspoons each chopped ...": a distribution word, not a name   # "1 cup your favorite dry rub": the cook's own choice, not a name
    text = re.sub(r"^(fresh|ripe|dry|dried|raw|cooked|frozen|whole),\s+", r"\1 ", text, flags=re.I)  # "fresh, crustless bread"
    text = re.sub(r"\b(?:homemade or store[- ]bought|store[- ]bought or homemade)\s+", "", text, flags=re.I)   # either is fine: no alternative
    such_as = re.search(r",?\s+(?:such as|like)\s+(?=[A-Z]|\w+\s+or\b).*$", text) or re.search(r",?\s+such as\b.*$", text, re.I)                      # "neutral oil, such as peanut, canola, or vegetable oil": examples, not alternatives
    examples = ""
    if such_as:
        text, examples = text[:such_as.start()], such_as.group(0).strip(" ,")
    text = LIST_OF_ALTERNATIVES_RE.sub(lambda m: re.sub(r",\s+(?:and/or\s+|or\s+)?|\s+and/or\s+", " or ", m.group(1)) + m.group(2), text, count=1)
    text = re.sub(r"\band/or\b", "or", text)                                                          # "Tajín and/or kosher salt"
    cut = re.search(r"[,;]", text)                       # name ends at the first comma or semicolon; the rest is prep
    head, prep = (text[:cut.start()], text[cut.end():]) if cut else (text, "")
    line.name = re.sub(r"\s+", " ", head).strip(" .,;:")
    leading = []
    while prep.strip() and line.name and all(w in LEADING_ADJECTIVES for w in line.name.lower().split()):
        if line.name.lower() == "orange" and line.amount is not None and not re.match(r"\s*(?:red|yellow|green|or)\b", prep, re.I):
            break                                                                 # "1 orange, cut into quarters": the fruit, not a colour
        noun, _, rest = prep.strip().partition(",")                               # "cubed sweet, ripe mango, from 2 mangoes": the noun follows the comma
        prepish = lambda s: all(w in ADVERB_OR_PREP_WORDS or w.endswith("ly") for w in s.lower().split())
        if not noun.strip() or (prepish(noun) and not prepish(line.name)):
            break                                                                 # "1 orange, halved": 'orange' is the fruit, 'halved' the prep
        leading.append(line.name)                                                # "trimmed, peeled, finely shredded carrot": every one before the noun
        line.name, prep = noun.strip(), rest
    if leading:
        prep = ", ".join(x for x in (*leading, prep.strip()) if x)
    if line.unit and line.amount is not None:                                      # "1 pound large or medium shrimp": sizes are prep, not the name
        sizes = re.match(rf"^((?:{SIZE_RE})(?:\s+or\s+(?:{SIZE_RE}))*)\s+(?=\S)", line.name, re.I)
        if sizes:
            prep = ", ".join(x for x in (sizes.group(1), prep.strip()) if x)
            line.name = line.name[sizes.end():]
    line.name = re.sub(r"\b(\w+) \1\b", r"\1", line.name, flags=re.I)             # a typo on the page: "ground ground cumin"
    line.name = re.sub(r"^fruit\s+", "", line.name, flags=re.I)                     # "1 fruit (2-3/8" dia) lemon"
    line.name = re.sub(r"^(roll|bun|loaf|slice|piece|head|bulb|can|jar)s?\s+(.*\b\1s?)$", r"\2", line.name, flags=re.I)   # "4 roll potato rolls": the unit said twice
    line.prep = " ".join(x for x in (prep.strip(), examples) if x) or None
    if line.amount is not None and not line.tail and line.unit is None:             # "4 garlic cloves" -> "4 cloves garlic" (the library's order)
        noun = re.match(r"^(.+?)\s+(cloves?|sprigs?|stalks?)$", line.name, re.I)
        if noun:
            line.tail = [noun.group(2).lower()]
            line.name = noun.group(1)
    lead_or = re.match(r"^or\s+(\d.*)$", line.name, re.I)                           # "1 large or 2 medium waxy potato"
    if lead_or:
        line.alts.append(lead_or.group(1))
        line.name = parse_line(lead_or.group(1)).name
    # an alternative with its own amount ("... or four 8-ounce bone-in thighs") is kept for the substitutions note
    alt = re.search(rf"\s+or\s+((?:\d[\d/ {VG}]*|[{VG}]|(?:{NUMBER_WORD_RE}))\s+\S.*)$", line.name, re.I)
    if alt and alt.start() > 0:
        line.alts.append(alt.group(1).strip())
        line.name = line.name[:alt.start()].strip()
    # clauses that belong to prep rather than the name
    for pattern in (r"\s+(?:and|with)\s+(?:their|its)\s+(?:juices?|liquid)\b.*$",    # "whole peeled tomatoes and their juices"
                    r"\s+from\s+(?:about\s+)?\d.*$",                                 # "chipotle chile from 1 can of ..."
                    r"\s+per\s+(?:pound|ounce|cup|quart|serving|portion)s?\s+of\s+.*$",                  # "Frank's RedHot per pound of chicken wings"
                    r"\s+per\s+\w+(?:\s+\w+)?$",                                     # "mole poblano per tortilla"
                    r"\s+plus\s+(?:more|extra|additional)\b.*$",                     # "kosher salt plus more for seasoning"
                    r"\s+for\s+(?:deep[- ])?(?:frying|coating|greasing|brushing|dusting|drizzling|rubbing|seasoning|basting)\b.*$",
                    r"\s+(?:for|to\s+grease)\s+(?:the\s+)?(?:pans?|dish|skillet|baking\s+sheet)\b.*$",                     # "Butter for pan", "Melted butter to grease pan"
                    r"\s+(?:about\s+)?[\d½¼¾⅓⅔⅛][\d½¼¾⅓⅔⅛/ ]*\s*(?:pounds?|ounces?|lbs?)\b.*$",                       # "eggplant 1 ½ pounds", "zucchini ¾ pound"
                    r"\s+from\s+the\s+.+$",                                          # "seasoning oil from the chinese vinaigrette"
                    r"\s+about\s+\d[\d/ ]*\s*(?:inch|inches|cm|-inch)\b.*$",         # "French bread about 12 inches long"
                    r"\s+and\s+(?:tender|fine|thin|soft|young)\s+stems?\b.*$",       # "cilantro leaves and fine stems"
                    r"\s+(?:tough\s+)?stems?\s+(?:removed|trimmed|discarded)\b.*$",                       # "kale tough stems removed"
                    r"\s+at\s+room\s+temperature\b.*$",
                    r"\s+tied\s+(?:together|with|up)\b.*$",
                    r"\s+in\s+(?:[\d/½¼¾⅓⅔⅛ -]+-inch|small|medium|large|fine|coarse)\s+dice\b.*$",            # "carrot in ¼-inch dice"
                    r"(?<!\bcut)(?<!\bsliced)(?<!\bdiced)(?<!\bchopped)\s+in\s+[\d/½¼¾⅓⅔⅛ -]+-inch\s+(?:pieces|chunks|cubes|slices|lengths|strips)\b.*$",      # "shiitake mushrooms in 1-inch pieces"
                    r"\s+[\d/½¼¾⅓⅔⅛ -]+-?\s*inch(?:es)?\s+thick\b.*$",                                       # "shoulder lamb chops 1-inch thick"
                    r"\s+made\s+from\s+.*$",                                                                 # "fresh bread crumbs made from rustic white bread"
                    r"\s+with\s+(?:a\s+little|very\s+little|some|most|no|all)\s+(?:of\s+(?:the|its)\s+)?fat\b.*$",     # "pork butt with very little fat left on"
                    r"\s+(?:well\s+|lightly\s+)?(?:beaten|melted|softened)$",                                       # "eggs well beaten", "butter melted"
                    r"\s+(?:tossed|dredged|dusted|coated)\s+(?:in|with)\b.*$",                                       # "raisins tossed in flour and shaken"
                    r"\s+(?:divided|cut)\s+(?:lengthwise\s+)?into\s+\d+\b.*$",                                      # "1 whole lime divided into 8 wedges"                                  # "thyme tied together"
                    r"\s+for\s+(?:the\s+)?(?:pasta|boiling|cooking|blanching|poaching)\s+water\b.*$",   # "kosher salt for pasta water"
                    PREPARED_TAIL):                                                  # "onion grated on a microplane grater"
        m = re.search(pattern, line.name, re.I)
        if (m and m.start() > 0 and not CHIPOTLE_CANNED_RE.search(line.name) and not FRUIT_SOURCE_RE.match(line.name)
                and not all(w in LEADING_ADJECTIVES for w in line.name[:m.start()].lower().split())):     # "raw peeled and deveined shrimp": 'raw' is not the name
            line.prep = " ".join(x for x in (m.group(0).strip(), line.prep) if x)
            line.name = line.name[:m.start()].strip()
    return line


# --- a count of sized pieces becomes one weight -------------------------------------------------------------------------------------

CONTAINER_WORDS = {"can", "cans", "pkg", "pkgs", "package", "jar", "jars", "bottle", "bottles", "bag", "bags", "box", "boxes",
                   "container", "containers", "carton", "cartons", "tub", "tubs", "bunch", "bunches", "envelope", "envelopes",
                   "packet", "packets", "pack", "packs"}


# Packages keep the page's bracket as written ("2 (15 ounce) cans": the bracket is one can's size). Bunches are NOT in
# this set: their bracket is a size when hyphenated ("2 3-ounce bunches") but the total otherwise.
PER_ITEM_PACKAGES = (CONTAINER_WORDS - {"bunch", "bunches"}) | {"block", "blocks", "pouch", "pouches", "log", "logs",
                                                                "tube", "tubes", "bar", "bars", "patty", "patties",
                                                                "packages", "pkg", "pkgs"}
IMPERIAL_WORD_RE = re.compile(r"\b(?:ounces?|oz|pounds?|lbs?)\b|\d\s*[-–]\s*(?:ounce|pound)", re.I)


def bracket_is_total(line: Line, text: str) -> bool:
    """Serious Eats writes the weight of the WHOLE count in brackets: '4 medium cloves (20g) garlic', '3 bunches (about
    2 1/2 pounds) broccoli rabe'. The library's convention is the opposite -- a bracket is ONE item's size ('2 (15 oz) cans',
    '4 (5 g) medium cloves'), and the nutrition calculator multiplies it by the count -- so a total is divided by the count
    when the line is written. Not touched: packages, a bracket that says 'each', a size range, a size given alongside a
    metric weight ('(3-ounce; 85 g)'), and ranges of counts."""
    if line.amount is None or line.amount_hi is not None or line.unit is not None or line.amount <= 1 or text not in line.parens:
        return False
    rest = list(line.parens)
    rest.remove(text)
    if any(not (imperial_part(o) and imperial_part(o)[1] == "inch" and not metric_part(o)) for o in rest):
        return False                                                      # (another bracket that is not a length -- a size AND a weight: left as the page wrote them)
    if any(w in PER_ITEM_PACKAGES for w in line.tail) or re.search(r"\b(?:each|per)\b", text, re.I) or paren_range(text):
        return False
    mp, imp = metric_part(text), imperial_part(text)
    if mp and not IMPERIAL_WORD_RE.search(text):
        return True                                                       # "(20g)", "(about 15g)"; not "(1 1/4-pound; 560g)", a size
    return bool(imp and not mp and imp[1] in ("oz", "lb") and re.match(r"\s*(?:about|approximately|roughly|~)\s", text, re.I))


def _is_garlic_clove(line: Line) -> bool:
    return bool(re.search(r"\bgarlic\b", line.name, re.I) and any(re.match(r"cloves?\b", w) for w in [*line.tail, *line.name.lower().split()]))


def per_item_g_text(grams: float) -> str:
    """One item's weight: whole grams, or a decimal under 10 g (a sprig is 2.4 g, not 2)."""
    return f"{round(grams, 1):g} g" if grams < 10 else g_text(grams)


def collapse_package_weight(line: Line) -> None:
    """'Four 5- to 6-ounce chicken thighs' -> 24 oz (the higher end of a range, times the count); 'Two 8-ounce potatoes' ->
    16 oz. The author's own metric figure is scaled the same way. Packages (cans, jars...) keep 'N (size) cans'."""
    if line.amount is None or line.amount_hi is not None or line.unit is not None or any(w in CONTAINER_WORDS for w in line.tail):
        return
    size = None
    for text in line.parens:
        rng = paren_range(text)
        imp = imperial_part(text)
        if rng and rng[2] in ("oz", "lb"):
            size = (rng[1], rng[2]); break
        if imp and imp[1] in ("oz", "lb"):
            size = (imp[0], imp[1]); break
    if not size:
        return
    author = next((mp for mp in (metric_part(t) for t in line.parens) if mp), None)
    count = line.amount
    line.amount, line.unit, line.tail = round(count * size[0], 4), size[1], []
    line.parens = [f"{round(author[0] * count, 4):g} {author[1]}"] if author else []
    pounds_if_large(line)


def pounds_if_large(line: Line) -> None:
    """Ounces from 16 up are written as pounds, to the nearest 1/4 lb ("20 oz" -> 1 1/4 lb; exactly 16 oz -> 1 lb).
    The author's own metric figure, when given, still decides the Metric quantity."""
    if line.unit != "oz" or line.amount is None:
        return
    top = line.amount_hi if line.amount_hi is not None else line.amount
    if top < 16:
        return

    def quarter_pounds(ounces: float) -> float:
        return max(0.25, math.floor(ounces / 16 * 4 + 0.5) / 4)

    line.amount = quarter_pounds(line.amount)
    if line.amount_hi is not None:
        line.amount_hi = quarter_pounds(line.amount_hi)
        if line.amount_hi == line.amount:
            line.amount_hi = None
    line.unit = "lb"


@dataclass
class Substitution:
    """'brown sugar or granulated sugar': the first is the ingredient; the rest are listed in the notes."""
    main: str
    alts: list                       # (Line | None, name): a Line when the alternative has its own amount
    metric_text: str | None = None   # hand-written substitutions (overrides csv) can word the Metric side differently

    def text(self, system: str) -> str:
        if system == "Metric" and self.metric_text:
            return f"{self.main} → {self.metric_text}"
        parts = []
        for line, name in self.alts:
            amount = (render_us(line) if system == "US" else render_metric(line)) if line is not None else ""
            parts.append(f"{amount} {name}".strip())
        return f"{self.main} → {' or '.join(parts)}"


# --- renames: certain kinds of line are written in the library's own words -------------------------------------------------------

FRUITS = r"limes?|lemons?|oranges?|grapefruits?|yuzus?"
# "juice from about 2 limes", "freshly squeezed juice from 1 whole lemon", "zest of 1 orange", "zest and juice from 1 lime"
FRUIT_SOURCE_RE = re.compile(
    rf"^(?:the\s+)?(?:(?:fresh|freshly[- ]squeezed|squeezed|grated|finely grated|freshly grated|finely chopped|finely minced|chopped|minced)\s+)*(?P<kind>juice|zest|peels?|rinds?)(?:\s+and\s+(?:(?:finely\s+|freshly\s+)?grated\s+)?(?:juice|zest))?\s+(?:(?:from|of)\s+)?"
    rf"(?:about\s+|approximately\s+|roughly\s+)?(?:(?P<n>\d+(?:\s+\d+/\d+)?|\d+/\d+|\d*\s*[{VG}]|{NUMBER_WORD_RE}|half(?:\s+an?)?|an?)\s+(?:to\s+\d+\s+)?(?:an?\s+)?)?"
    rf"(?:(?:whole|large|medium|small|big|navel|Meyer|fruit|ripe)\s+)*(?P<fruit>{FRUITS})\b", re.I)
# chipotles that come from a can of chipotles in adobo, however the author words it
CHIPOTLE_CANNED_RE = re.compile(r"\bchipotles?\b(?:\s+(?:chil(?:i|e)s?|peppers?))?.*?\b(?:in\s+adobo|adobo|from\s+\d+\s+cans?)\b", re.I)
CHIPOTLE_DRIED_RE = re.compile(r"\bdried\b.*\bchipotles?\b|\bchipotles?\b.*\bdried\b", re.I)
CANNED_CHIPOTLE_NAME = "chipotle chilis, canned in adobo sauce"
CANNED_CHIPOTLE_MASTER = "chipotle peppers in adobo sauce"     # the master's own entry for it
DRIED_CHIPOTLE_NAME = "chipotle chilis, dried"
PREP_BEFORE_CHIPOTLE = re.compile(r"^((?:finely |roughly |coarsely )?(?:minced|chopped|diced|sliced|mashed|pureed))\s+", re.I)


def apply_renames(line: Line) -> str | None:
    """Rewrites a line in the library's words where a kind of line has a fixed wording (the user's rename table).
    Returns the name to MATCH against the master when it differs from the name shown (None = match the shown name)."""
    name = line.name
    bare = re.match(r"^(?:(?:fresh|freshly squeezed|squeezed|grated|finely grated|freshly grated)\s+)*(juice|zest)$", name, re.I)
    if bare:                                                # "fresh juice (from 1 lemon)", "3/4 cup juice (4 whole lemons)": the fruit is named beside it
        context = " ".join([line.prep or "", *line.trailing, line.raw])
        fruit_in = re.search(rf"\b({FRUITS})\b", context, re.I)
        if fruit_in:
            fruit = re.sub(r"s$", "", fruit_in.group(1).lower())
            if line.unit is None:                           # "Fresh juice from 1/2 lemon (about 1 tablespoon; 15ml)": the bracket gives the volume
                for text in line.trailing + line.parens:
                    vol = next((VOLUME_IN_PAREN.search(part) for part in text.split(";") if VOLUME_IN_PAREN.search(part)), None)
                    if vol:
                        line.amount, line.amount_hi, line.unit = parse_number(vol["a"]) or 1.0, None, UNIT_MAP[vol["u"].lower()]
                        break
            if line.unit:
                line.name = f"{fruit} {bare.group(1).lower()}"
                return line.name
    m = FRUIT_SOURCE_RE.match(name)
    if m:
        fruit = re.sub(r"s$", "", m["fruit"].lower())
        if line.unit is None:                               # "Fresh juice from 1/2 lemon (about 1 tablespoon; 15ml)": the bracket gives a volume
            for text in line.trailing + line.parens:
                vol = next((VOLUME_IN_PAREN.search(part) for part in text.split(";") if VOLUME_IN_PAREN.search(part)), None)
                if vol:
                    line.amount, line.amount_hi, line.unit = parse_number(vol["a"]) or 1.0, None, UNIT_MAP[vol["u"].lower()]
                    break
        if line.unit:                                       # a volume is given: "2 tablespoons juice from 2 limes" -> "2 tbsp lime juice"
            line.name = f"{fruit} {m['kind'].lower()}"
            return line.name
        word = (m["n"] or "1").lower()
        count = NUMBER_WORDS.get(word) or (0.5 if word.startswith("half") else 1 if word in ("a", "an") else parse_number(word) or 1.0)
        line.amount = line.amount if line.amount is not None else float(count)
        verb = {"juice": "juiced", "zest": "zested"}.get(m["kind"].lower(), "peel only")
        line.name = f"{fruit}{'s' if (line.amount or 1) > 1 else ''}, {verb}"
        return fruit
    if CHIPOTLE_CANNED_RE.search(name) and not CHIPOTLE_DRIED_RE.search(name):
        lead = PREP_BEFORE_CHIPOTLE.match(name)
        if lead:
            line.prep = ", ".join(x for x in (lead.group(1).lower(), line.prep) if x)
        line.name = CANNED_CHIPOTLE_NAME
        return CANNED_CHIPOTLE_MASTER
    if CHIPOTLE_DRIED_RE.search(name):
        line.name = DRIED_CHIPOTLE_NAME
        return line.name
    # "1/2 recipe vanilla pastry cream": the generic ingredient, and the amount kept as written ("½ recipe"), which is
    # how much of the other recipe's batch the nutrition counts
    batch = re.match(r"^(?:(double|half)\s+)?(recipes?|batch(?:es)?)\s+(?:of\s+|for\s+)?(.+)$", name, re.I)
    if batch:
        n = (line.amount if line.amount is not None else 1.0) * {"double": 2, "half": 0.5}.get((batch.group(1) or "").lower(), 1)
        word = "batch" if batch.group(2).lower().startswith("batch") else "recipe"
        if n > 1.01:
            word += "es" if word == "batch" else "s"
        line.name, line.amount, line.amount_hi, line.unit, line.parens, line.tail = batch.group(3).lower(), None, None, None, [], []
        line.fixed_us = line.fixed_metric = f"{fmt_range(n, None)} {word}"
        return line.name
    if re.search(r"\s+recipe$", name, re.I):                # a reference to another recipe: becomes the generic ingredient
        line.name = re.sub(r"\s+recipe$", "", name, flags=re.I).lower()
        for text in line.trailing:                          # "(1 pound)" after the name gives the quantity
            imp = imperial_part(text)
            if imp and imp[1] in ("oz", "lb") and line.unit is None:
                mp = metric_part(text)                      # keep only the author's metric figure, so the US side shows no duplicate
                line.amount, line.amount_hi, line.unit, line.tail = imp[0], None, imp[1], []
                line.parens = [f"{mp[0]:g} {mp[1]}"] if mp else []
                break
        return line.name
    return None


# --- rendering a parsed line in one unit system ---------------------------------------------------------------------------

def _pluralize(word: str, amount: float | None, unit: str | None = None) -> str:
    forms = COUNT_FORMS.get(word)
    if not forms:
        return word
    if unit == "inch":                  # "1 1/2 inch piece": the one piece is 1 1/2 inches long
        return forms[0]
    return forms[1] if amount is not None and amount > 1.01 else forms[0]


def _amount_text(line: Line) -> str:
    return fmt_range(line.amount, line.amount_hi) if line.amount is not None else ""


RANGE_PAREN_RE = re.compile(rf"^({NUM})\s*-?\s*to\s*({NUM})\s*-?\s*(ounces?|oz|pounds?|lbs?|inch(?:es)?)\b", re.I)


def paren_range(text: str) -> tuple[float, float, str] | None:
    """'5- to 6-ounce' -> (5, 6, 'oz'): a package size given as a range."""
    m = RANGE_PAREN_RE.match(text.strip())
    if not m:
        return None
    return parse_number(m.group(1)) or 0.0, parse_number(m.group(2)) or 0.0, _canon_prose_unit(m.group(3))


def _paren_us(text: str) -> str | None:
    rng = paren_range(text)
    if rng:
        return f"({fmt_number(rng[0])} to {fmt_number(rng[1])} {rng[2]})"
    imp = imperial_part(text)
    if imp and imp[1] in ("oz", "fl oz", "lb", "inch"):        # package / piece sizes: "(15 oz)", "(4 inch)"
        return f"({fmt_number(imp[0])} {imp[1]})"
    return None                       # metric-only or free-text brackets are dropped from a US quantity


# Drinks and liquid cooking ingredients, whose "12-ounce can" is fluid ounces; a "14-ounce can diced tomatoes" is a weight even when
# the page also gives its volume in ml.
LIQUID_NAME_RE = re.compile(r"\b(beer|lager|ale|stout|cider|soda|seltzer|cola|water|milk|cream|juice|stock|broth|wine|sake|rum|vodka|"
                            r"whiske?y|bourbon|liqueur|vinegar|clamato|syrup)\b", re.I)


def _paren_us_item(line: Line, text: str) -> str | None:
    """_paren_us, but a page total ('3 bunches (about 2 1/2 pounds)') is written as one item's size ('3 (13 oz) bunches')."""
    if bracket_is_total(line, text):
        imp = imperial_part(text)
        if imp:
            ounces = max(0.25, round(imp[0] * (16 if imp[1] == "lb" else 1) / (line.amount_hi or line.amount) * 4) / 4)        # to the nearest 1/4 oz
            return f"({fmt_number(ounces)} oz)"
    us = _paren_us(text)
    if (us and us.endswith(" oz)") and not us.endswith(" fl oz)") and line.unit is None and LIQUID_NAME_RE.search(line.name)
            and any((mp := metric_part(t)) and mp[0] and mp[1] in ("ml", "l") for t in line.parens)):
        us = us[:-4] + " fl oz)"                       # "One 12-ounce (355ml) can root beer": the ounces are fluid ounces, not a weight
    return us


def localize_units_short(text: str) -> str:
    """'minus 1 teaspoon' -> 'minus 1 tsp' (the library's short unit names)."""
    return re.sub(rf"\b({PROSE_UNIT})\b", lambda m: _canon_prose_unit(m.group(1)), text, flags=re.I)


VOLUME_IN_PAREN = re.compile(rf"(?:about\s+|approximately\s+)?(?P<a>{NUM})(?:{RANGE_SEP}(?P<b>{NUM}))?\s*(?P<u>cups?|tablespoons?|teaspoons?|tbsp|tsp)\b", re.I)


def us_equivalent(line: Line) -> tuple[float, float | None, str, str]:
    """For a line the page wrote metric-first ('555g (19 1/2 ounces; about 4 1/4 cups) flour'): its US measure, as
    (amount, amount_hi, unit, extra). Cups and spoons are preferred (the library writes them; '1 1/2 cups plus 1 tablespoon'
    keeps its 'plus 1 tbsp' as extra), then ounces / pounds; the table fills in when the page gives neither."""
    for text in line.parens:                                      # ounces first, as the author gives them (never converted to pounds)
        for part in text.split(";"):
            both = re.search(rf"({NUM})\s*(?:pounds?|lbs?)\s*(?:and\s*)?({NUM})\s*(?:ounces?|oz)\b", part, re.I)
            if both:
                return (parse_number(both.group(1)) or 0.0) * 16 + (parse_number(both.group(2)) or 0.0), None, "oz", ""
            ounces = re.search(rf"(?<![\w/]){NUM}\s*(?:ounces?|oz)\b(?!\s*\))", part, re.I) if not re.search(r"fl(?:uid)?\.?\s*oz", part, re.I) else None
            if ounces:
                number = re.match(NUM, ounces.group(0))
                return parse_number(number.group(0)) or 0.0, None, "oz", ""
            pounds = re.search(rf"({NUM})\s*(?:pounds?|lbs?)\b", part, re.I)
            if pounds:
                return (parse_number(pounds.group(1)) or 0.0) * 16, None, "oz", ""
    for text in line.parens:                                      # no weight given: cups and spoons
        for part in text.split(";"):
            m = VOLUME_IN_PAREN.search(part)
            if m:
                plus = re.match(rf"\s*plus\s+({NUM})\s*({PROSE_UNIT})\b", part[m.end():], re.I)
                extra = f"plus {fmt_number(parse_number(plus.group(1)) or 0)} {_canon_prose_unit(plus.group(2))}" if plus else ""
                return parse_number(m["a"]) or 0.0, (parse_number(m["b"]) if m["b"] else None), UNIT_MAP[m["u"].lower()], extra
    for text in line.parens:
        for part in text.split(";"):
            imp = imperial_part(part)
            if imp and imp[1] == "fl oz":
                return imp[0], None, imp[1], ""
    top = line.amount_hi if line.amount_hi is not None else line.amount
    if line.unit in ("g", "kg"):
        return max(0.25, round(top * (1000 if line.unit == "kg" else 1) / G_PER_OZ * 4) / 4), None, "oz", ""
    if line.unit in ("ml", "l"):
        return max(0.25, round(top * (1000 if line.unit == "l" else 1) / ML_PER_FL_OZ * 4) / 4), None, "fl oz", ""
    return top, None, line.unit, ""


def render_us(line: Line) -> str:
    if line.fixed_us is not None:
        return line.fixed_us
    if line.amount is None:
        return ""
    if line.unit in ("g", "kg", "ml", "l"):                    # the US recipe carries no metric figures
        amount, amount_hi, unit, extra = us_equivalent(line)
        us = dataclasses.replace(line, amount=amount, amount_hi=amount_hi, unit=unit, parens=[], extra=extra or line.extra)
        return render_us(us)                                    # baking-by-weight lines stay in ounces: no pounds conversion here
    top = line.amount_hi if line.amount_hi is not None else line.amount
    parts = [_amount_text(line)]
    if line.unit:
        parts.append("cups" if line.unit == "cup" and top > 1.01 else line.unit)
    parts += [p for p in (_paren_us_item(line, t) for t in line.parens) if p]
    parts += [_pluralize(w, top, line.unit) if w in COUNT_FORMS else w for w in line.tail]
    if line.extra:
        parts.append(line.extra)
    return " ".join(parts)


def _author_metric_for(line: Line) -> tuple[float, str] | None:
    for text in line.parens:
        mp = metric_part(text)
        if mp:
            return mp
    return None


def render_metric(line: Line) -> str:
    if line.fixed_us is not None:
        return line.fixed_metric if line.fixed_metric is not None else line.fixed_us
    if line.amount is None:
        return ""
    top = line.amount_hi if line.amount_hi is not None else line.amount
    if line.unit in ("tbsp", "tsp", "cup") or line.unit is None and not line.parens:
        return render_us(line)
    parts = []
    if line.unit in ("oz", "lb", "fl oz", "quart", "pint", "gallon", "inch"):
        author = _author_metric_for(line)
        if author and line.amount_hi is None:
            parts.append(metric_value_to_library(author[0], author[1], line.unit))
        elif line.amount_hi is not None:
            lo, hi = convert_us_to_metric(line.amount, line.unit), convert_us_to_metric(line.amount_hi, line.unit)
            parts.append(f"{lo.rsplit(' ', 1)[0]} to {hi}" if lo and hi else _amount_text(line))
        else:
            parts.append(convert_us_to_metric(line.amount, line.unit) or f"{_amount_text(line)} {line.unit}")
        parts += [_pluralize(w, top, line.unit) if w in COUNT_FORMS else w for w in line.tail]
        return " ".join(parts)
    if line.unit in ("g", "kg", "ml", "l", "cm"):
        parts = [_amount_text(line), line.unit.replace("l", "L") if line.unit == "l" else line.unit]
        parts += [_pluralize(w, top, line.unit) if w in COUNT_FORMS else w for w in line.tail]
        return " ".join(parts)
    # no unit: a count, optionally with a package size in brackets ("1 (15 ounce) can")
    parts = [_amount_text(line)]
    items = []                                               # (who wrote it, bracket): ONE bracket is kept, the library's "one item's size"
    for text in line.parens:
        rng = paren_range(text)
        imp = imperial_part(text)
        mp = metric_part(text)
        if rng:                                              # a size range: converted from the table (the author's bracket would give one end)
            lo, hi = convert_us_to_metric(rng[0], rng[2]), convert_us_to_metric(rng[1], rng[2])
            items.append(("table", f"({lo.rsplit(' ', 1)[0]} to {hi})" if lo and hi else f"({fmt_number(rng[0])} to {fmt_number(rng[1])} {rng[2]})"))
        elif any(paren_range(t) for t in line.parens):
            continue
        elif bracket_is_total(line, text) and mp and mp[1] in ("g", "kg"):         # the page's total -> one item's weight
            each = 5.0 if _is_garlic_clove(line) else mp[0] * (1000 if mp[1] == "kg" else 1) / top     # the library's rule: a clove is 5 g
            items.append(("author", f"({per_item_g_text(each)})"))
        elif bracket_is_total(line, text) and imp:
            items.append(("author", f"({per_item_g_text((imp[0] * (G_PER_LB if imp[1] == 'lb' else G_PER_OZ)) / top)})"))
        elif mp:
            items.append(("author", f"({metric_value_to_library(mp[0], mp[1], imp[1] if imp else 'oz')})"))
        elif imp:
            conv = convert_us_to_metric(imp[0], imp[1])
            items.append(("table", f"({conv})" if conv else f"({fmt_number(imp[0])} {imp[1]})"))
    if items:
        # "One 28-ounce (794g) can" has a bracket for the size and one for the weight: they say the same thing, so keep one --
        # the author's own metric figure when there is one ("(15.5-ounce each) cans (880 g)": 'each' means the size is per can, the weight a total)
        authors = [t for who, t in items if who == "author"]
        tables = [t for who, t in items if who == "table"]
        each = any(re.search(r"\beach\b", t, re.I) for t in line.parens)
        parts.append((tables or authors)[0] if each else (authors or tables)[0])
    parts += [_pluralize(w, top, line.unit) if w in COUNT_FORMS else w for w in line.tail]
    return " ".join(parts)


# --- prep folding ----------------------------------------------------------------------------------------------------------

def fold_prep(prep: str | None) -> str | None:
    """The prep text, cleaned; cross-references, brackets and optional notes are dropped (the directions cover them).
    Long prep is kept: the prep pipeline sorts its comma pieces into prep / brand / alternative / usage."""
    if not prep:
        return None
    prep = re.sub(r"\(\s*[~≈]?\s*\d[^)]*\b(?:g|kg|ml|l|cm|grams?)\b[^)]*\)", "", prep)     # metric weights of the item
    prep = CROSS_REF_RE.sub("", prep)
    prep = re.sub(r"\s*\([^()]*\)", "", prep)                                                 # other bracketed asides
    prep = re.sub(r"\s+,", ",", re.sub(r"\s+", " ", prep)).strip(" ,;.")
    if re.match(rf"or\s+(?:\d|(?:{NUMBER_WORD_RE})\b)", prep, re.I):
        return None                                  # "or 2 boneless thighs": an alternative with its own amount, not prep
    prep = re.sub(r"^(?:or|and)\s+", "", prep)
    prep = re.sub(rf",?\s+or\s+(?:use\s+)?(?:\d|[{VG}]|(?:{NUMBER_WORD_RE})\b).*$", "", prep, flags=re.I)   # "washed, or 3 cups frozen spinach": the alternative is in the notes
    if not prep or len(prep) > 160 or "(" in prep or "optional" in prep.lower():
        return "divided" if re.match(r"divided\b", prep or "", re.I) else None      # "divided; for table salt, use half..." keeps "divided"
    return prep


# --- text (directions, notes, description) ------------------------------------------------------------------------------------

BAKING_WORDS = re.compile(r"\b(oven|preheat|bake|baking|broil|broiler|roast|roasting)\b", re.I)
# One pass with three alternatives (so a rewritten temperature is never scanned again):
#   "400°F (200°C)"  |  "200°C (400°F)"  |  a bare "400°F"
TEMPERATURE = re.compile(r"(?P<f1>\d{2,3})\s*°\s*F\s*\(\s*(?:about\s*)?(?P<c1>\d{2,3})\s*°\s*C\s*\)"
                         r"|(?P<c2>\d{2,3})\s*°\s*C\s*\(\s*(?P<f2>\d{2,3})\s*°\s*F\s*\)"
                         r"|(?P<f3>\d{2,3})\s*°\s*F\b")
PROSE_UNIT = r"(?:tablespoons?|teaspoons?|tbsp\.?|tsp\.?|cups?|fluid ounces?|fl\.? ?oz\.?|ounces?|oz\.?|pounds?|lbs?\.?|quarts?|pints?|gallons?|inch(?:es)?)"
MEASURE_PAREN = re.compile(rf"(?P<amt>{NUM}(?:{RANGE_SEP}{NUM})?)\s*(?P<hy>-)?\s*(?P<unit>{PROSE_UNIT})(?P<dot>\.?)\s*\((?P<paren>[^)]*)\)", re.I)
BARE_IMPERIAL = re.compile(rf"(?<![\w/.])(?P<amt>{NUM}(?:{RANGE_SEP}{NUM})?)\s*(?P<hy>-)?\s*(?P<unit>fluid ounces?|fl\.? ?oz\.?|ounces?|oz\b\.?|pounds?|lbs?\b\.?)(?![\w(])", re.I)
BARE_INCH = re.compile(rf"(?<![\w/.])(?P<amt>{NUM}(?:{RANGE_SEP}{NUM})?)\s*(?P<hy>-)?\s*(?:inch(?:es)?|in\.)\b(?!\s*\()", re.I)
METRIC_PAREN_LEFTOVER = re.compile(r"\s*\((?:~|about\s+|approximately\s+)?\d[\d.,/\s]*(?:\s*(?:to|-|–)\s*[\d.]+)?\s*(?:g|kg|ml|l|cm|mm|grams?|liters?)\b[^)]*\)", re.I)


def _canon_prose_unit(word: str) -> str:
    w = re.sub(r"[.\s]", "", word.lower())
    if w.startswith("fl"):
        return "fl oz"
    return UNIT_MAP.get(w, UNIT_MAP.get(w.rstrip("s"), w))


def _c_from_f(f: float, baking: bool) -> int:
    c = (f - 32) * 5 / 9
    return int(round(c / 5) * 5) if baking else int(round(c))


# "425 to 450°F": both ends are temperatures (else the Metric text reads "425 to 230°C")
TEMPERATURE_RANGE = re.compile(r"\b(?P<a>\d{3})\s*(?:to|-|–)\s*(?P<b>\d{3})\s*°\s*F\b")
# "9-by-13-inch (23-by-33-cm)", "9 x 13 inches": both sides are measures (else the Metric text reads "9-by-33-cm")
DIMENSIONS = re.compile(r"\b(?P<a>\d+(?:\.\d+)?)(?:[\s-]*inch(?:es)?)?(?P<sep>[\s-]*(?:by|x|×)[\s-]*)(?P<b>\d+(?:\.\d+)?)(?P<hy>[\s-]*)inch(?:es)?\b"
                        r"(?:\s*\((?P<paren>[^()]*?\d[^()]*?(?:cm|centimet(?:er|re)s?))\))?")


def localize_dimensions(m: re.Match, system: str) -> str:
    written = m.group(0)[: m.start("paren") - m.start() - 1].rstrip(" (") if m["paren"] else m.group(0)
    if system == "US":
        return written
    given = re.findall(r"\d+(?:\.\d+)?", m["paren"] or "")
    cms = [float(x) for x in given[:2]] if len(given) >= 2 else [float(m["a"]) * CM_PER_INCH, float(m["b"]) * CM_PER_INCH]
    a, b = (f"{round(c) if c >= 5 else round_half_cm(c):g}" for c in cms)
    by = "x" if "x" in m["sep"] or "×" in m["sep"] else "by"
    return f"{a}-{by}-{b}-cm" if "-" in m["hy"] else f"{a} {by} {b} cm"


def localize_text(text: str, system: str) -> str:
    """Rewrites the measures in running text for one unit system ("US" or "Metric")."""
    if not text:
        return text
    text = TEMPERATURE_RANGE.sub(lambda m: f"{m['a']}°F to {m['b']}°F", text)
    text = DIMENSIONS.sub(lambda m: localize_dimensions(m, system), text)

    def is_baking(m) -> bool:
        return bool(BAKING_WORDS.search(text[max(0, m.start() - 100): m.end() + 30]))

    def temperature(m):
        f = m["f1"] or m["f2"] or m["f3"]
        if system == "US":
            return f"{f}°F"
        baking = is_baking(m)
        c = m["c1"] or m["c2"] or str(_c_from_f(int(f), baking))     # the author's own Celsius wins
        return f"{c}°C ({f}°F)" if baking else f"{c}°C"

    text = TEMPERATURE.sub(temperature, text)

    def with_paren(m):
        mp = metric_part(m["paren"])
        if not mp:
            return m.group(0)                                   # a bracket that isn't a metric figure: leave it
        unit = _canon_prose_unit(m["unit"])
        written = f"{m['amt']}{m['hy'] or ' '}{m['unit']}{m['dot']}"
        if system == "US":
            return written
        if unit in ("tbsp", "tsp", "cup"):
            return written                                      # spoons and cups stay in the Metric recipe
        hyphen = "-" if m["hy"] else " "
        return metric_value_to_library(mp[0], mp[1], unit if unit in ("lb", "oz") else "").replace(" ", hyphen if mp[1] == "cm" else " ")

    text = MEASURE_PAREN.sub(with_paren, text)
    if system == "US":
        return re.sub(r"\s{2,}", " ", METRIC_PAREN_LEFTOVER.sub("", text))

    def bare(m):
        unit = _canon_prose_unit(m["unit"])
        amt = m["amt"]
        parts = re.split(RANGE_SEP, amt)
        nums = [parse_number(p) for p in parts]
        if any(n is None for n in nums):
            return m.group(0)
        conv = [convert_us_to_metric(n, unit) for n in nums]
        if not all(conv):
            return m.group(0)
        if len(conv) == 1:
            return conv[0]
        return f"{conv[0].rsplit(' ', 1)[0]} to {conv[1]}"

    text = BARE_IMPERIAL.sub(bare, text)

    def inch(m):
        parts = re.split(RANGE_SEP, m["amt"])
        nums = [parse_number(p) for p in parts]
        if any(n is None for n in nums):
            return m.group(0)
        cms = [n * CM_PER_INCH for n in nums]
        big = cms[-1] >= 5
        vals = [f"{round(c) if big else round_half_cm(c):g}" for c in cms]   # prose: "25-cm pan", "1.5-cm dice"
        joined = " to ".join(vals)
        return f"{joined}-cm" if m["hy"] else f"{joined} cm"

    return BARE_INCH.sub(inch, text)


# --- ingredient resolution against the master -------------------------------------------------------------------------------

# Words about HOW an ingredient is prepared or presented, not WHAT it is: peeled off when matching, and when a new
# master entry has to be made (so "stemmed and chopped lacinato kale" is entered as "lacinato kale").
PREP_DESCRIPTORS = ("single-serving", "mildly flavored", "slab", "skinned and cubed", "skinned", "well packed", "peeled and deveined", "deveined", "jumbo", "extra large", "homemade or store bought", "store bought or homemade", "homemade", "store bought", "melted", "stemmed and chopped",
                    "very thinly sliced", "thinly sliced", "roughly chopped", "finely chopped", "finely minced", "finely diced",
                    "chopped", "grated", "shredded", "minced", "diced", "sliced", "crumbled", "pitted", "drained", "peeled",
                    "freshly picked", "fresh picked", "picked", "freshly squeezed", "freshly cracked", "freshly ground",
                    "cold", "warm", "ice cold", "chilled", "boiling", "lukewarm", "tap", "filtered", "heaping", "other",
                    "trimmed", "regular", "thick cut", "extra thick", "dutch process", "good quality", "high quality")
# Words that may describe the ingredient itself: peeled off only to find an existing match, never to name a new entry.
DESCRIPTORS = PREP_DESCRIPTORS + ("bone in skin on", "skin on bone in", "skin-on", "skin on", "bone in", "fresh", "ripe", "large", "small",
                                  "medium", "toasted", "cooked", "raw", "whole", "packed", "old fashioned", "reduced sodium",
                                  "low sodium", "boneless skinless", "boneless", "skinless", "very soft", "red ripe", "very ripe", "firm ripe", "shelled")
MODIFIERS = ("bone in skin on", "boneless skinless", "unsalted", "salted", "boneless", "skinless", "bone in", "ground", "dried", "frozen",
             "smoked", "light", "dark", "reduced sodium", "low sodium")
GENERIC_HEADS = {"lettuce", "oil", "cheese", "sauce", "vinegar", "sugar", "flour", "salt", "milk", "cream", "butter", "broth", "paste", "powder",
                 "seeds", "beans", "rice", "noodles", "wine", "juice", "syrup", "mustard", "yogurt", "stock", "bread", "pasta", "rolls", "buns", "crackers",
                 "chorizo", "sausage", "sausages", "chiles", "chilies", "chillies", "peppers", "olives", "oregano", "chocolate", "clams", "potatoes", "peas",
                 "cider", "meat", "lentils"}
ALT_ADJECTIVES = {"candied", "ground", "canned", "bottled", "jarred", "whole", "green", "red", "white", "black", "yellow", "orange", "brown", "purple", "pink", "golden", "sweet", "hot", "mild", "spicy", "dark", "light", "regular", "plain", "smoked",
                  "large", "small", "baby", "wild", "fresh", "dried", "frozen", "ripe", "firm", "natural", "unsweetened", "flat", "short", "long",
                  "Chinese", "Japanese", "Italian", "Thai", "Greek", "Mexican", "Spanish", "Hungarian", "French", "Korean", "Indian", "American"}
HEAD_NOUNS = GENERIC_HEADS | {"ghee", "schmaltz", "tallow", "drippings", "fat", "lard", "shortening", "margarine", "creamer", "spray", "mayonnaise", "mayo", "ketchup", "honey",
                              "buttermilk", "water", "beer", "rum", "whiskey", "bourbon", "gin", "vodka", "tequila", "brandy", "molasses", "jam", "jelly"}
BROTH_RE = re.compile(r"\b(broth|stock|bouillon)\b")
FRUIT_PRODUCT_RE = re.compile(r"^(lime|lemon|orange|grapefruit)s? (?:juice|zest|peel)$")
# a page's wording -> the master's: plain words the master spells more specifically
ALIASES = {"ground black pepper": "black pepper", "ground white pepper": "white pepper", "freshly ground black pepper": "black pepper",
           "sugar": "granulated sugar", "olive oil": "extra virgin olive oil", "parmigiano reggiano": "parmesan cheese",
           "parmigiano reggiano cheese": "parmesan cheese", "grated parmigiano reggiano": "parmesan cheese",
           "buffalo hot sauce": "hot sauce", "louisiana style hot sauce": "hot sauce", "other louisiana style hot sauce": "hot sauce",
           "pepper": "black pepper", "cracked pepper": "black pepper", "fresh cracked pepper": "black pepper", "freshly ground pepper": "black pepper",
           "ground pepper": "black pepper", "fresh ground pepper": "black pepper", "freshly cracked pepper": "black pepper"}
# prep verbs that never name a product on their own: a leading run of them ("seeded and finely diced", "snipped") moves to the
# prep when the rest of the name is a known ingredient (Resolver.split_leading_prep; the master guards real products)
LEADING_PREP_VERBS = ("chopped", "minced", "diced", "cubed", "quartered", "halved", "snipped", "seeded", "deseeded", "stemmed", "rinsed",
                      "julienned", "torn", "slivered", "sliced", "grated", "crumbled", "melted", "softened", "beaten", "whisked", "toasted",
                      "trimmed", "cored", "scrubbed", "cleaned", "mashed", "smashed", "crushed", "pureed", "puréed", "washed", "steamed",
                      "boiled", "picked", "zested", "juiced", "cracked", "pounded", "pulverized", "scraped", "shaved", "peeled", "deveined", "sifted", "drained", "unpeeled", "broken", "chilled", "shelled")
# ... except where the prep word and the food make a product you buy that way (blanched almonds and hulled seeds are not on the list at all)
LEADING_PREP_PRODUCTS = {"seeded": r"\b(?:breads?|rolls?|buns?|bagels?|raisins|crackers?)$", "crushed": r"^ice$", "cubed": r"^ice$",
                         "cracked": r"^ice$|\bwheat$", "shaved": r"katsuobushi|bonito", "toasted": r"\bsesame (?:seed )?oil$"}
# a first option that is only an adjective: the food is in the other option ("skin-on or skinless salmon fillets")
# "A or B <noun>" where A alone is another food than "A <noun>": cranberry beans, cashew butter, hazelnut flour, cherry preserves
FORM_NOUNS = {"beans", "bean", "butter", "flour", "flours", "meal", "preserves", "jam", "jelly", "marmalade", "juice", "oil", "sauce", "paste", "vinegar",
              "syrup", "milk", "powder", "seeds", "seed", "leaves", "liqueur", "brandy", "extract", "tea", "purée", "puree", "pulp", "zest", "peel",
              "bread", "crumbs", "crackers", "noodles", "sorbet", "ice", "stock", "broth", "bones", "schnapps", "bitters", "greens", "sprouts", "blossoms",
              "flowers", "chips", "salt", "sugar", "sausage", "sausages", "nectar", "cider", "honey", "molasses", "starch", "cream", "yogurt", "roe",
              "liver", "livers", "stems", "tops", "shells", "eggs", "fat", "pie", "cake", "cookies", "muffins", "soup", "salsa", "relish", "chutney"}
SOURCE_FOODS = {"almond", "apple", "apricot", "avocado", "banana", "barley", "beef", "beet", "blackberry", "blueberry", "buckwheat", "carrot", "cashew",
                "celery", "cherry", "chestnut", "chicken", "chickpea", "clementine", "coconut", "corn", "cranberry", "currant", "duck", "elderberry", "fig",
                "fish", "goose", "grape", "grapefruit", "guava", "hazelnut", "lamb", "lemon", "lime", "lychee", "macadamia", "mandarin", "mango", "meat",
                "melon", "oat", "orange", "passion fruit", "peach", "peanut", "pear", "pecan", "pineapple", "pistachio", "plum", "pomegranate", "pork",
                "quince", "quinoa", "raspberry", "rice", "rose", "rye", "sesame", "soy", "spelt", "strawberry", "sunflower", "tangerine", "tomato", "turkey",
                "veal", "walnut", "watermelon"}
FRAGMENT_WORDS = {"day", "old", "long", "coarse", "coarsely", "fine", "black", "red", "green", "white", "yellow", "brown", "dark", "light", "chopped", "sliced",
                  "minced", "ground", "whole", "leaves", "dried", "fresh", "raw", "cooked", "large", "small", "medium", "thin", "thick", "salted", "unsalted",
                  "roasted", "toasted", "smoked", "plain", "regular", "short", "drained"}
# words that only describe the piece on sale or how it was kept: they stay in the line's name, but the lookup may look past them
LOOSE_LEAD_RE = re.compile(r"((?:(?:very|well|lightly|totally)[\s-]+)?(?:moist|plump|long|slender|thin|unblemished|firm|crisp|sturdy|cold|lean|ready-to-cook|day-old|thin-sliced|tail-on|tail-off|"
                           r"heads-on|blanched|roasted|dry-roasted|boiled|flaked|packed|scalded|splintered|smooth-skinned|cooked|equal-size|stemmed|well-(?:drained|rinsed|chilled|cleaned))|very\s+(?=fresh\b))"
                           r"[\s,]+(?:and\s+)?(?=\S)", re.I)
# a name that is nothing but describing words ("fresh", "boneless skinless") is a line that was cut short: it must not match anything
_BARE = (r"(?:fresh|frozen|raw|dried|cooked|whole|sliced|chopped|minced|grated|peeled|drained|toasted|large|small|medium|boneless|skinless|"
         r"bone-in|ground|cold|hot|warm|black|white|red|green|sweet|rich|salted|unsalted|plain|light|dark|ripe|canned|crushed|shredded|diced|pitted|"
         r"packed|melted|softened|torn|leaves|thick|thin|firm|lean|smoked|roasted|shelled|cleaned|washed|husked|stemmed|cubed|chilled|full-fat)")
BARE_WORDS_RE = re.compile(rf"{_BARE}(?:[\s,]+(?:and\s+|or\s+)?{_BARE})*", re.I)
OPTION_ADJECTIVES = {"skin-on", "bone-in", "jarred", "canned", "bottled", "refrigerated", "dried", "semisweet", "bittersweet", "persian",
                     "ground", "wild", "imported", "regular", "homemade", "smoked"}
_LEAD_ADVERBS = r"(?:very|finely|coarsely|roughly|thinly|thickly|freshly|lightly|slightly|well|evenly|fine|thin)"
LEADING_PREP_RE = re.compile(
    rf"^((?:(?:{_LEAD_ADVERBS})\s+)*(?:{'|'.join(LEADING_PREP_VERBS)})(?:(?:\s*(?:,|and|or|,\s*and)\s*|\s+)(?:(?:{_LEAD_ADVERBS})\s+)*(?:{'|'.join(LEADING_PREP_VERBS)}))*)\s+(?=\S)", re.I)
ADVERB_RE = re.compile(r"^(?!only\b|family\b|early\b|daily\b|jelly\b|belly\b|holly\b|lily\b|italy\b)[a-z]{4,}ly\s+(?=\S)")   # "freshly minced garlic"

# Brand names are stripped to the generic ingredient (the user's rule); in drink recipes they stay in the shown name
# (the match is still on the generic ingredient). (pattern, generic replacement)
BRAND_RULES = [
    (r"\bFrank['’]?s(?:\s+Red\s?Hot)?(?:\s+(?:Original|Buffalo|Wings))*(?i:\s+sauce)?", "hot sauce"),
    (r"(?i:\bdiamond crystal\s+)", ""), (r"\bMorton(?:'s)?\s+", ""), (r"\bDuke'?s\s+", ""), (r"\bHellmann'?s\s+", ""),
    (r"\bBest Foods\s+", ""), (r"\bKikkoman\s+", ""), (r"\bHeinz\s+", ""), (r"\bBarilla\s+", ""), (r"\bKnorr\s+", ""),
    (r"\bSwanson\s+", ""), (r"\bPepperidge Farm\s+", ""), (r"\bSargento\s+", ""), (r"\bMaldon\s+", ""), (r"\bKerrygold\s+", ""),
    (r"\bLand O'?\s?Lakes\s+", ""), (r"\bPhiladelphia\s+", ""), (r"\bVelveeta\s+", ""), (r"\bTabasco\s+", ""),
    (r"\bKing Arthur(?: Baking| Flour)?\s+", ""), (r"\bBob'?s Red Mill\s+", ""), (r"\bGold Medal\s+", ""), (r"\bDomino\s+", ""),
    (r"\bBulleit\s+", ""), (r"\bCruzan\s+", ""), (r"\bCarpano Antica\s+", ""), (r"\bJack Daniel'?s\s+", ""), (r"\bMakers? Mark\s+", ""),
    (r"\bDiamond(?:\s+Crystal)?\s+(?=kosher\s+salt)", ""),
    (r"\b[A-Z][\w'’.&-]*\s+brand\s+", ""),                                 # "Wonderbread brand hamburger bun"
]


def strip_brands(name: str) -> str:
    out = name
    for pattern, generic in BRAND_RULES:
        out = re.sub(pattern, generic, out)
    return re.sub(r"\s+", " ", out).strip() or name


def chili(text: str) -> str:
    """'chile' -> 'chili'; 'chiles' / 'chilies' -> 'chilis' (the library's spelling; the user's ruling). Keeps the capital of the first letter.
    Spanish names ("chiles de arbol") keep 'chile(s)'."""
    text = re.sub(r"\bChiles\b(?!\s+de\b)|\bChilies\b", "Chilis", text)
    text = re.sub(r"\bChile\b(?!\s+de\b)", "Chili", text)
    text = re.sub(r"\bchiles\b(?!\s+de\b)|\bchilies\b", "chilis", text)
    return re.sub(r"\bchile\b(?!\s+de\b)", "chili", text)


def squash(text: str) -> str:
    text = re.sub(r"\bfilets?\b", lambda m: m.group(0).replace("filet", "fillet"), text.lower())   # filet / fillet
    text = re.sub(r"\bstock\b", "broth", text)                                                      # stock and broth are one ingredient
    return re.sub(r"\s+", " ", text.replace("-", " ")).strip()


def suspicious_name(name: str) -> bool:
    """A name that is really a sentence fragment: such a thing must never become a master entry."""
    low = name.lower()
    low = re.sub(r"\b\d+\s?l\b", "", low)                                                             # "Crystal 60 L malt"
    low = re.sub(r"\b\d{1,2}%", "", low)                                                                 # "1% milk", "2% milk" are real names
    return bool(re.search(r"\d|;|\b(?:plus|from|made through|such as|your choice|if desired)\b", low)) or len(low.split()) > 8


class Resolver:
    def __init__(self, master: IngredientMaster, source: str = SOURCE):
        self.master, self.source = master, source
        self.lookup: dict[str, int] = {}
        self.new: dict[int, str] = {}                  # ids created this run -> first recipe name
        self.cleaned: Counter = Counter()              # (page name, matched master name) of non-direct matches
        self.needs_rule: list = []                     # (fragment, recipe) names refused as master entries
        self._build()

    def _add(self, key: str, ing_id: int) -> None:
        if key:
            self.lookup.setdefault(key, ing_id)

    def _index_name(self, spelling: str, ing_id: int) -> None:
        s = chili(squash(spelling))
        self._add(s, ing_id)
        self._add(name_key(s), ing_id)
        m = re.match(r"^(.*?)\s*\((.*?)\)\s*$", s)           # "green onions (scallions)": both words are names
        if m:
            for part in (m.group(1), m.group(2)):
                self._add(squash(part), ing_id)
                self._add(name_key(squash(part)), ing_id)

    def _build(self) -> None:
        for key, entry in self.master.entries.items():
            for spelling in [entry["name"], *entry.get("names", {}), *entry.get("aliases", [])]:
                self._index_name(spelling, int(key))

    @staticmethod
    def candidates(name: str) -> list[str]:
        n = squash(re.sub(r"^[\s,.;:)]+|[\s,.;:(]+$", "", name))
        n = re.sub(r"\(.*?\)", "", n).strip()
        n = re.split(r",|\bsuch as\b", n)[0].strip()
        n = re.sub(r"\s+(?:optional|to taste|for serving)$", "", n)
        n = chili(squash(ALIASES.get(n, n)))
        # low-sodium broth is its own ingredient: the "low sodium" word is kept when the thing is a broth
        keep = {"low sodium", "reduced sodium"} if BROTH_RE.search(n) else set()
        out, cur = [n], n
        changed = True
        while changed:
            changed = False
            lead = re.match(r"(?:and|or|to)\s+(?=\S)", cur)          # "peeled and finely grated daikon" loses 'peeled' and leaves "and finely ..."
            if lead:
                cur = cur[lead.end():]
                out.append(cur)
                changed = True
                continue
            for d in sorted(DESCRIPTORS, key=len, reverse=True):
                d = squash(d)
                if d not in keep and cur.startswith(d + " "):
                    cur = cur[len(d) + 1:]
                    out.append(cur)
                    changed = True
                    break
            else:
                adverb = ADVERB_RE.match(cur)
                if adverb:
                    cur = cur[adverb.end():]
                    out.append(cur)
                    changed = True
        result = []
        for c in out:                                    # each form, then its "x, modifier" forms ("pork chops, bone in")
            result.append(c)
            for mod in MODIFIERS:
                if c.startswith(mod + " ") and mod not in keep:
                    result.append(f"{c[len(mod) + 1:]}, {mod}")
        return list(dict.fromkeys(x for x in result if x))

    @staticmethod
    def entry_name(name: str) -> str:
        """The name a NEW master entry is made under: the page's wording without its prep words ('melted ...',
        'stemmed and chopped ...'), stock as broth, 'low sodium' hyphenated -- and never a brand."""
        n = chili(strip_brands(" ".join(name.split()).strip(" ,.;:()")))
        changed = True
        while changed:
            changed = False
            lead = re.match(r"(?:and|or|to)\s+(?=\S)", n, re.I)     # what is left of "peeled and finely grated daikon" once 'peeled' is gone
            if lead:
                n = n[lead.end():]
                changed = True
                continue
            for d in sorted(PREP_DESCRIPTORS, key=len, reverse=True):
                spelling = re.escape(d).replace("\\ ", "[ -]")
                m = re.match(spelling + r"\s+(?=\S)", n, re.I)
                if m:
                    n = n[m.end():]
                    changed = True
                    break
            else:
                adverb = ADVERB_RE.match(n.lower())
                if adverb:
                    n = n[adverb.end():]
                    changed = True
        n = re.sub(r"\bstock\b", "broth", n, flags=re.I)
        return re.sub(r"\b(low|reduced)[ -]sodium\b", lambda m: f"{m.group(1).lower()}-sodium", n, flags=re.I)

    def _lookup(self, name: str):
        wanted = protected_qualifiers(name)
        for i, cand in enumerate(self.candidates(name)):
            if BARE_WORDS_RE.fullmatch(cand.strip()) and cand.strip().lower() not in self.master.name_to_id:    # a reviewed spelling still counts
                continue
            for key in (cand, name_key(cand)):
                ing_id = self.lookup.get(key)
                if ing_id is not None and self.master._qualifiers_ok(ing_id, wanted):
                    return ing_id, ("direct" if i == 0 else "cleaned")
        for cand in self.candidates(name):                      # "lime juice", "grated fresh lemon zest": the fruit's own entry
            fruit = FRUIT_PRODUCT_RE.match(cand)
            if fruit:
                for key in (fruit.group(1), fruit.group(1) + "s"):
                    if self.lookup.get(key) is not None:
                        return self.lookup[key], "cleaned"
        return None, "new"

    def known(self, name: str) -> int | None:
        """The master id this name already matches, or None. Never creates an entry."""
        ing_id, _ = self._lookup(name)
        if ing_id is None:
            clean = self.entry_name(name)
            if clean and clean != name:
                ing_id, _ = self._lookup(clean)
        return ing_id if ing_id is not None else self._lookup_loose(name)

    def _lookup_loose(self, name: str) -> int | None:
        """The entry behind describing words: "long red chiles" -> red chiles, "roasted shelled pistachios" -> pistachios."""
        cur = name
        while m := LOOSE_LEAD_RE.match(cur):
            cur = cur[m.end():]
            for form in (cur, self.entry_name(cur)):
                ing_id, _ = self._lookup(form) if form else (None, "")
                if ing_id is not None:
                    return ing_id
            cur = self.entry_name(cur)
        return None

    def resolve(self, name: str, recipe_name: str = "") -> tuple[int | None, str]:
        """(master id, how). id is None for a name that is really a sentence fragment: it is reported and left out of
        the master instead of becoming an entry."""
        ing_id, how = self._lookup(name)
        if ing_id is None:
            clean = self.entry_name(name)
            if clean and clean != name:
                ing_id, how = self._lookup(clean)
        if ing_id is None:
            ing_id, how = self._lookup_loose(name), "cleaned"
        if ing_id is not None:
            if how == "cleaned":
                self.cleaned[(squash(name), self.master.display_name(ing_id))] += 1
            return ing_id, how
        clean = self.entry_name(name)
        if BARE_WORDS_RE.fullmatch(clean) or suspicious_name(clean):
            self.needs_rule.append((clean, recipe_name))
            return None, "needs_rule"
        ing_id, how = self.master.resolve_or_create(clean)
        if how == "new":
            entry = self.master.entries[str(ing_id)]
            entry["note"] = entry.get("note") or f"from {self.source}: {recipe_name}"[:120]
            self.new[ing_id] = recipe_name
            self._index_name(clean, ing_id)
        return ing_id, how

    @staticmethod
    def split_alternatives(name: str) -> list[str]:
        """'vegetable or canola oil' -> ['vegetable oil', 'canola oil']; 'A or B' -> [A, B]; single names unchanged."""
        n = re.split(r",|\bsuch as\b", name)[0].strip()
        n = re.sub(r"\s+or\s*$", "", n)                                               # "neutral oil or" (the rest was cut as prep)
        parts = [re.sub(r"^(?:other|any other)\s+", "", p.strip()) for p in re.split(r"\s+or\s+", n) if p.strip()]    # "peanut or other neutral oil"
        parts = [p for p in parts if not re.match(r"(?:(?:an?|any)\s+)?(?:mix|combination|blend)\b|both\b", p, re.I)]   # "white or black sesame seeds or a mix", "red or green cherries or combination"
        if len(parts) < 2:
            return [parts[0] if parts else n]
        out = []
        for i, p in enumerate(parts[:-1]):
            # the noun comes from the nearest later option that has one: "red or white wine or stock" -> "red wine"
            later = [q.split() for q in parts[i + 1:]]
            last = next((q for q in later if len(q) >= 2 and q[-1].lower() in HEAD_NOUNS), None) \
                or next((q for q in later if len(q) >= 2), parts[-1].split())    # "peanut, rice bran, … or grape seed oil" -> "peanut oil"
            pw = p.split()
            prepish = lambda w: w.lower() in ADVERB_OR_PREP_WORDS or w.lower().endswith("ly") or w.lower() in LEADING_ADJECTIVES or w.lower() == "squeezed"
            if len(pw) > 1 and all(prepish(w) for w in pw[:-1]) and pw[-1].lower() not in HEAD_NOUNS \
                    and not (pw[-1] in ALT_ADJECTIVES or pw[-1].lower() in ALT_ADJECTIVES) \
                    and last[-1].lower() in HEAD_NOUNS | {"tomatoes", "pears", "apples", "mushrooms", "onions"}:
                one = Resolver.split_alternatives(" or ".join([pw[-1], *parts[i + 1:]]))[0]   # "halved cherry or grape tomatoes": "cherry" decides, "halved" rides along
                if one != pw[-1]:
                    out.append(" ".join([*pw[:-1], one]))
                    continue
            complete = pw[-1].lower() in HEAD_NOUNS or pw[-1].lower().endswith(("milk", "cream", "butter", "cheese", "yogurt"))   # "sour cream", "buttermilk": already a whole ingredient
            complete = complete or (len(pw) == 1 and re.match(r"^[a-z]{3,}(?<!s)s$", pw[0]) is not None and pw[0] not in ALT_ADJECTIVES)   # "raisins or dried cranberries"
            if complete:
                out.append(p)
            elif pw[-1][:1].isupper() and last[0][:1].isupper() and len(last) >= 2 and not last[-1][:1].isupper():
                out.append(f"{p} {last[-1]}")                           # "ripe Bartlett or Anjou pears" -> "ripe Bartlett pears"
            elif (len(pw) == 1 or (all(w.lower() in ADVERB_OR_PREP_WORDS or w in ALT_ADJECTIVES or w.lower() in ALT_ADJECTIVES for w in pw[:-1]) and (pw[-1] in ALT_ADJECTIVES or pw[-1].lower() in ALT_ADJECTIVES))) and len(last) >= 2 and not (last[0][:1].isupper() and last[-1][:1].isupper()):   # not "curacao or Grand Marnier" -> "curacao Marnier"
                own = [w for w in pw if not (w.lower() in ADVERB_OR_PREP_WORDS or w.lower().endswith("ly"))]   # "finely chopped red" -> ["red"]
                lead = 0                                                # the other option's own adjectives, as many as the first option has:
                while lead < len(last) - 1 and lead < max(1, len(own)) and (last[lead] in ALT_ADJECTIVES or last[lead].lower() in ALT_ADJECTIVES):
                    lead += 1                                           # "smoked Spanish paprika" -> "paprika", "dark brown sugar" -> "brown sugar"
                tail = last[1:] if len(pw) == 1 else last[max(lead, 1):]   # "sweet Hungarian or smoked Spanish paprika" -> "sweet Hungarian paprika"
                forms = [i for i, w in enumerate(last) if w.lower() in ("fillets", "fillet", "steaks", "chops", "thighs", "breasts", "legs", "wings")]
                if len(pw) == 1 and forms and forms[0] >= 2:
                    tail = last[forms[0]:]                              # "cod or striped bass fillets with skin" -> "cod fillets with skin"
                elif len(pw) == 1 and not (pw[0] in ALT_ADJECTIVES or pw[0].lower() in ALT_ADJECTIVES) and len(last) > 2:
                    if last[-1].lower() in GENERIC_HEADS:               # "balsamic or apple cider vinegar" -> "balsamic vinegar"
                        out.append(f"{p} {last[-1]}")
                    else:
                        out.append(p)                                   # "eggplant, zucchini or baby pattypan squash": "eggplant" is already a food
                    continue
                out.append(f"{p} {' '.join(tail)}")                     # "vegetable or canola oil" -> "vegetable oil"
            elif len([w for w in pw if not (w.lower() in ADVERB_OR_PREP_WORDS or w.lower().endswith("ly"))]) <= 2 and last and last[-1] in GENERIC_HEADS and pw[-1] != last[-1] \
                    and not pw[-1].lower().endswith(last[-1].lower()) and not pw[-1].lower().startswith("fra"):   # not "flaxseeds seeds", "creme fraiche cream"
                out.append(f"{p} {last[-1]}")                           # "peanut, rice bran, or neutral oil" -> "rice bran oil"
            elif last[-1].lower() in ("fillets", "steaks") and pw[-1].lower() not in ("fillets", "fillet", "steaks", "steak"):
                out.append(f"{p} {last[-1]}")                           # "silver hake, cod, haddock or bass fillets" -> "silver hake fillets"
            else:
                out.append(p)
        return out + [parts[-1]]

    def first_option(self, name: str, names: list[str]) -> str:
        """The ingredient of an "A or B" line. split_alternatives borrows B's noun for A ("vegetable or canola oil" ->
        "vegetable oil"); when that borrowed form is not a known food but A on its own, or A with B's last word, is
        ("sake or dry sherry" -> "sake", not "sake sherry"; "pumpkin or butternut squash" -> "pumpkin";
        "instant or fine ground polenta" -> "instant polenta"), that form is used."""
        carried = names[0]
        if len(names) < 2 or self.known(carried) is not None:
            return carried
        bare = re.split(r"\s+or\s+", re.split(r",|\bsuch as\b", name)[0].strip())[0].strip()
        last = names[-1].split()
        tails = [" ".join(last[i:]) for i in range(min(1, len(last) - 1), len(last))]          # "white Swiss chard" -> "Swiss chard", "chard"
        cands = [bare, *(f"{bare} {t}" for t in tails)]
        if len(bare.split()) == 1 and (bare.lower() in LEADING_ADJECTIVES | OPTION_ADJECTIVES):
            cands = [*(f"{bare} {t}" for t in tails), *tails[:1]]                # "red or white Swiss chard" -> "Swiss chard"
        head = last[-1].lower() if last else ""
        for cand in cands:
            if cand and cand != carried:
                if cand == bare and (head in FORM_NOUNS and re.sub(r"^(?:fresh|cooked|raw|dried)\s+", "", bare.lower()) in SOURCE_FOODS
                                     or set(re.split(r"[\s-]+", bare.lower())) <= FRAGMENT_WORDS):
                    continue                                                 # "cashew or other nut butter" is not cashews
                rest, _ = self.split_leading_prep(cand)
                if self.known(rest) is not None:
                    return cand
        return carried

    def split_leading_prep(self, name: str) -> tuple[str, str]:
        """_split_leading_prep; when that leaves an unknown name that starts with describing words, the prep word behind them
        moves too: "moist chopped dried figs" -> ("moist dried figs", "chopped")."""
        rest, lead = self._split_leading_prep(name)
        if lead or self.known(rest) is not None:
            return rest, lead
        kept, cur = "", rest
        while m := LOOSE_LEAD_RE.match(cur):
            kept, cur = kept + m.group(0), cur[m.end():]
            after, lead = self._split_leading_prep(cur)
            if lead and self.known(after) is not None:
                return kept.rstrip(" ,") + " " + after, lead
        return rest, ""

    def _split_leading_prep(self, name: str) -> tuple[str, str]:
        """'seeded and finely diced tomatoes' -> ('tomatoes', 'seeded and finely diced'); ('name', '') when nothing moves.
        The master is the guard: a name that is itself an entry or alias as written ("diced tomatoes", "slivered almonds",
        "minced garlic", "crushed red pepper") is a product and stays whole; otherwise the leading prep words move to the
        prep, but only when what is left is a known ingredient."""
        kept = re.match(r"(pitted|cooked)\s*(?:,\s*and|,|and)?\s+(?=\S)", name, re.I)   # "pitted and torn green olives" (bought pitted), "cooked pureed pumpkin" ('cooked' stays in names)
        if kept:
            rest, lead = self._split_leading_prep(name[kept.end():])
            return (f"{kept.group(1)} {rest}", lead) if lead else (name, "")
        m = LEADING_PREP_RE.match(name)
        if not m or not m.group(1).strip(" ,"):
            return name, ""
        whole, how = self._lookup(name)
        if whole is not None and how == "direct":
            return name, ""
        # where the prep may end: after each prep verb of the run. The shortest cut that leaves a product as written wins
        # ("toasted slivered almonds" -> "slivered almonds", toasted), else the longest cut that leaves a known food
        verb_re = re.compile(rf"\b(?:{'|'.join(LEADING_PREP_VERBS)})\b", re.I)
        cuts = [v.end() for v in verb_re.finditer(m.group(1))]
        best = None
        for cut in cuts:
            rest = name[cut:].strip(" ,")
            if not rest or re.match(r"(?:and|or)\b", rest, re.I):
                continue
            rid, rhow = self._lookup(rest)
            if rid is not None and rhow == "direct":
                best = cut
                break
            if self.known(rest) is not None:
                best = cut
        if best is None:
            return name, ""
        lead_text = name[:best]
        rest = name[best:].strip(" ,")
        target = self.known(rest)
        words = set(re.findall(r"[a-zé]+", lead_text.lower()))
        entry_name = self.master.display_name(target).lower()
        verbs = {w for w in words if w in {v.lower() for v in LEADING_PREP_VERBS}}
        if verbs and all(re.search(rf"\b{w}\b", entry_name) for w in verbs):   # the entry itself is that form: "crushed red pepper flakes", "whole peeled tomatoes"
            return name, ""
        if any(re.search(p, rest, re.I) for w, p in LEADING_PREP_PRODUCTS.items() if w in words):   # "seeded rye bread", "crushed ice"
            return name, ""
        lead = re.sub(r"\s*,\s*", " and ", lead_text.strip(" ,"))
        lead = re.sub(rf"\b({'|'.join(LEADING_PREP_VERBS)})\s+(?=(?:{_LEAD_ADVERBS}\s+)*(?:{'|'.join(LEADING_PREP_VERBS)})\b)", r"\1 and ", lead, flags=re.I)   # "peeled seeded" -> "peeled and seeded"
        lead = re.sub(r"\s+and\s+and\s+", " and ", lead)
        toasted_last = re.match(r"^(.+?)\s+and\s+((?:lightly\s+)?toasted)$", lead, re.I)
        if toasted_last:                                                # "finely chopped toasted almonds": they are toasted first
            lead = f"{toasted_last.group(2)}, then {toasted_last.group(1)}"
        if lead[:1].isupper():                                          # "Freshly grated Parmesan": the capital belongs to the name
            lead = lead[0].lower() + lead[1:]
            rest = rest[0].upper() + rest[1:]
        return rest, lead

    def resolve_line(self, name: str, recipe_name: str = "") -> int | None:
        """The ingredient for a line: with "A or B" it is A (B is an optional substitution, listed in the notes)."""
        return self.resolve(self.split_alternatives(name)[0], recipe_name)[0]


# --- suggestions for the review report ---------------------------------------------------------------------------------------

# Suggestions only (the user decides): (restriction id, label, pattern that suggests it, pattern that cancels the suggestion).
# The "cancels" patterns are the false positives found so far: plant milks and nut butters are not dairy, rice / tapioca
# flours and noodles are not gluten, sweet potatoes are not nightshades, oyster crackers / king oyster mushrooms are not shellfish...
SUGGEST = [
    (2, "dairy", r"\b(milk|cream|butter|cheese|yogh?urt|ghee|whey|buttermilk|mozzarella|parmesan|parmigiano|reggiano|pecorino|romano|grana padano|manchego|halloumi|brie|gouda|provolone|asiago|fontina|ricotta|mascarpone|cr[eè]me fra[iî]che|custard|kefir|paneer|gruy[eè]re|cotija|feta|cheddar|queso|jocoque|stracchino|casein|shokupan|ranch dressing|malted milk|nutella)\b",
        r"\b(?:coconut|almond|oat|soy|rice|cashew|hemp|nut|peanut|cocoa|shea|apple|vegan|non-?dairy|dairy-free)\s+(?:milk|cream|butter|yogh?urt|cheese|creamer)\b|\bbutter (?:lettuce|beans?|nut|pickle|oil)\b|\bbutternut\b|\bcream of tartar\b|\bice cream (?:cone|sandwich)\b"),
    (1, "gluten", r"\b(flour|bread|breadcrumbs?|crumbs|pasta|spaghetti|linguine|penne|orzo|macaroni|noodles?|ramen|udon|couscous|barley|rye|wheat|seitan|panko|tortillas?|pita|lavash|naan|brioche|baguette|rolls?|buns?|bagels?|croissants?|crackers?|cookies?|biscuits?|pretzels?|dough|pastry|crust|phyllo|filo|wonton wrappers?|dumpling wrappers?|semolina|bulgur|farro|spelt|matzo|graham|soy sauce|shoyu|teriyaki|beer|lager|ale|malt|stout|pancake mix|shokupan|festivals?|hoagie|malted)\b",
        r"\b(?:rice|tapioca|chickpea|almond|coconut|corn|potato|mung bean|glass|cellophane|bean thread|buckwheat|cassava|sweet rice|glutinous|oat|gram|besan|masa|arrowroot|sorghum|teff|millet|pho|rice stick)\b[ -]*(?:flour|noodles?|vermicelli|paper|starch|pasta|crackers?|cakes?)|\bgluten[- ]free\b|\bpretzel salt\b|\b(?:corn|rice|almond|coconut) (?:flour|tortillas?)\b|\bflour tortillas? chips\b|\bginger ale\b|\bcorn tortillas?\b"),
    (3, "fish", r"\b(fish|salmon|tuna|cod|anchov(?:y|ies)|sardines?|trout|halibut|mackerel|worcestershire|bonito|dashi|snapper|tilapia|haddock|haddie|herring|sea bass|bass|sole|carp|eel|pollock|surimi|mahi|swordfish|branzino|sierra|flounder|catfish|kippers?)\b",
        r"\bfish mint\b|\bfish sauce substitute\b|\bbass guitar\b"),
    (4, "shellfish", r"\b(shrimps?|prawns?|crabs?|lobsters?|clams?|mussels?|oysters?|scallops?|crawfish|crayfish|squid|calamari|octopus|cuttlefish|abalone|conch|langoustines?)\b",
        r"\boyster (?:crackers?|mushrooms?)\b|\bking oyster\b|\bscallop squash\b|\bsea scallions\b"),
    (5, "peanut", r"\bpeanuts?\b", r"\bpeanut[- ]free\b"),
    (6, "tree nut", r"\b(almonds?|walnuts?|pecans?|cashews?|pistachios?|hazelnuts?|macadamias?|pine nuts?|brazil nuts?|chestnuts?|candlenuts?|praline|amaretto|marzipan|nutella|dukkah|frangelico|filberts?)\b", r"\bwater chestnuts?\b"),
    (9, "soy", r"\b(soy|soya|soybeans?|tofu|tempeh|edamame|miso|natto|tamari|shoyu|teriyaki|hoisin|doubanjiang|douchi|gochujang|maggi|ponzu|kecap|fermented bean curd|bean curd)\b", r"\bsoy[- ]free\b|\bsoy lecithin\b"),
    (10, "nightshade", r"\b(tomato(?:es)?|tomatillos?|potato(?:es)?|eggplants?|aubergines?|paprika|piment[oó]n|cayenne|chil(?:i|e|li|es|is|ies)|chiltep[ií]n|bell peppers?|jalape[nñ]os?|serranos?|poblanos?|habaneros?|guajillos?|anchos?|arbol|[aá]rbol|aji|aj[ií]|pepperoncini|pimientos?|pimentos?|tajin|taj[ií]n|harissa|sriracha|gochujang|gochugaru|goji|salsa|ketchup|hot sauce|hot pepper|peppers?|merken|giardiniera|chorizo|chamoy|pico de gallo|shatta|sambal|french fries|fries|hash browns?|tater tots?|british chips)\b",
        r"\b(?:black|white|pink|green|sichuan|szechuan|long)\s+(?:pepper|peppercorns?)\b|\bpeppercorns?\b|\b(?:sweet|yam)\s+potato(?:es)?\b|\bpeppermint\b|\bpepper mint\b"),
    (11, "egg", r"\b(eggs?|mayonnaise|mayo|aioli|meringue|hollandaise|egg noodles?|custard|cole slaw|coleslaw)\b", r"\beggplants?\b|\bvegan mayo\b|\begg[- ]free\b"),
    (12, "sesame", r"\b(sesame|tahini|halva|halvah|za'?atar|benne|dukkah)\b", r""),
    (13, "mustard", r"\b(mustard|dijon)\b", r""),
    (14, "sulfite", r"\b(wine|sherry|vermouth|port|marsala|madeira|champagne|prosecco|dried (?:apricots?|fruit|mango|cherries|cranberries|currants)|olives?|pickles?|pickled|cornichons?|vinegar|balsamic|capers?|beer|lager|sauerkraut|horseradish|giardiniera|chimichurri)\b",
        r"\b(?:distilled )?white vinegar\b(?!.*(?:wine|cider|rice|balsamic))|\bdistilled vinegar\b|\bcream of tartar\b"),
]


def suggest_restrictions(name: str) -> list[dict]:
    low = name.lower().replace("’", "'")
    found = []
    for rid, label, pattern, unless in SUGGEST:
        m = re.search(pattern, low)
        if m and not (unless and re.search(unless, low)):
            found.append({"id": rid, "restriction": label, "because": m.group(0)})
    return found

# --- tags ---------------------------------------------------------------------------------------------------------------------------

CATEGORY_TAGS = {
    "dessert": 35, "desserts": 35, "breakfast": 36, "breakfast and brunch": 36, "brunch": 36,
    "snacks": 37, "snack": 37, "appetizers and hors d'oeuvres": 37, "appetizer": 37,
    "soups and stews": 2, "soup": 2, "stew": 2, "chili": 2, "cold soup": 2, "gazpacho": 2,
    "pasta": 1, "pizza": 1, "pasta and pizza": 1,
    "sandwiches": 4, "burgers": 4, "burger": 4, "sandwich": 4,
    "curry": 6, "curries": 6, "stir fry": 11, "stir-fry": 11,
    "grilling": 22, "barbecue": 22, "bbq": 22,
    "cocktail": 45, "cocktails": 45, "drinks": 44, "drink": 44, "beverages": 44, "beverage": 44, "smoothies": 44, "smoothie": 44,
    "rum": 45, "whiskey": 45, "whisky": 45, "tequila": 45, "gin": 45, "vodka": 45, "coffee": 44,     # spirit categories are cocktails
    "cake": [46, 35], "cakes": [46, 35], "pie": [47, 35], "pies": [47, 35], "ice cream": [48, 35],   # their own tag AND dessert
    "quick and easy": 38, "quick dinners": 38,
    "fruit desserts": 35, "candy": 35, "frosting": 35, "pastry": 35, "pancake": 36, "breakfast sweets": 36,
    "beer and wine": 44, "non-alcoholic": 44,
    "sides": 49, "side dish": 49, "side dishes": 49,                                                    # Sides: its own tag
    "jam / jelly": 50, "jam": 50, "jams and jellies": 50, "jelly": 50, "jams": 50,                      # Jams & jellies: its own tag
    "rubs and marinades": 51, "sauce": 51, "sauces": 51, "condiments and sauces": 51, "marinades": 51, "rubs": 51,   # Rubs, marinades & sauces: one tag
    "pesto": 51,
    "cookies": 35, "cookie": 35, "chocolate chip cookies": 35, "puddings and custards": 35, "caramel": 35,                          # desserts
    "sorbet and sherbet": [48, 35], "cupcakes": [46, 35], "cornbread": 46,                                                          # cornbread: Cakes only, not Dessert
    "champagne cocktails": 45, "other drinks": 44, "milkshake": 44, "liqueur and fortified wines": 44, "beef stew": 2,
    "guacamole": 52, "salsa": 52, "dip": 52, "dips": 52,                                                                             # Dips: its own tag
    "bread": 53, "breads": 53, "quick bread": 53, "quick breads": 53,
    "crepe": 36, "crepes": 36, "yeast bread": 53, "bread pudding": 35,
    "popsicles": 35, "popsicle": 35, "shortbread cookies": 35, "brownies": 35, "tea": 44, "sangria": 45, "muffins": [36, 46],        # muffins: Breakfast + Cakes
    "tacos": 12, "layer cakes": [46, 35], "icebox cakes": [46, 35], "sheet cakes": [46, 35], "doughnuts": 35, "tarts": [47, 35], "brandy and cognac": 45, "hot chocolate and cocoa": [44, 35], "hot chocolate": [44, 35], "biscuit": 53, "biscuits": 53, "mezcal": 45, "cheesecakes": [46, 35], "dressings and vinaigrettes": 51, "chimichurri": 51, "hummus": 52, "bars": 35, "blondies": 35, "crumbles": 35, "hot dog": 4, "popcorn": 37,
    "rolls": 53, "banana bread": [46, 35], "french toast": 36, "ice cream sandwiches and bars": [48, 35], "gelato": [48, 35], "cheesecake": [46, 35], "waffle": 36, "waffles": 36,                                                                                                     # Breads: its own tag
}


# categories that name a meal type or a kind of food, not a dish style: deliberately without a tag
UNTAGGED_CATEGORIES = {"dinner", "lunch", "entree", "mains", "condiment", "condiments", "ingredient", "spice mix", "sausage", "syrup", "salad", "salads"}


def tag_ids_for(categories: list, keywords, name: str) -> list[int]:
    found = set()
    words = [c.lower() for c in categories or []]
    if isinstance(keywords, str):
        words += [k.strip().lower() for k in keywords.split(",")]
    for w in words:
        if w in CATEGORY_TAGS:
            found.update(CATEGORY_TAGS[w] if isinstance(CATEGORY_TAGS[w], list) else [CATEGORY_TAGS[w]])
    if re.search(r"\bcocktail\b", name, re.I):
        found.add(45)
    if 45 in found:
        found.add(44)                    # a cocktail is a drink
    return sorted(found)


# --- review report --------------------------------------------------------------------------------------------------------------------

def build_review(ctx: "Context", aligned: int) -> dict:
    """Everything the aligner had to judge, for a human to skim -- written to external_review_report.json."""
    master, resolver, review = ctx.resolver.master, ctx.resolver, ctx.review
    new_rows = []
    for ing_id, recipe in sorted(resolver.new.items()):
        entry = master.entries[str(ing_id)]
        suggested = suggest_restrictions(entry["name"])
        new_rows.append({"id": ing_id, "name": entry["name"], "first_seen_in": recipe, "violates": entry.get("violates"),
                         "suggested_restrictions": suggested,
                         "suggested_diet_flags": sorted(suggest_flags({"name": entry["name"], "violates": [s["id"] for s in suggested]}))})
    return {
        "recipes_aligned": aligned,
        "new_ingredients": {"count": len(new_rows), "undecided": sum(1 for r in new_rows if r["violates"] is None), "items": new_rows},
        "loose_matches": [{"page_name": a, "matched_to": b, "lines": n} for (a, b), n in resolver.cleaned.most_common()],
        "optional_substitutions_in_notes": [{"recipe": r, "text": t} for r, t in review["substitutions"]],
        "needs_a_rule": [{"recipe": r, "text": t} for t, r in resolver.needs_rule],
        "optional_lines_moved_to_notes": [{"recipe": r, "line": l} for r, l in review["optional"]],
        "long_prep_dropped": [{"recipe": r, "prep": p} for r, p in review["dropped_prep"]],
        "lines_split_in_two": [{"recipe": r, "line": l} for r, l in review["split_lines"]],
        "unrecognised_units": dict(review["unknown_units"]),
        "categories_without_a_tag": dict(review["unmapped_categories"].most_common()),
        "recipes_without_servings": review["no_servings"],
        "nutrition_divided": review.get("nutrition_divided", []),
        "sub_recipes": review.get("sub_recipes", []),                 # linked recipes standing in for a line; aligned=False: re-align once they are
    }


# --- the whole page -> records ------------------------------------------------------------------------------------------------------

def split_equipment(text: str | None) -> list[str]:
    items = []
    for chunk in re.split(r"\n", text or ""):
        parts = re.split(r",\s+(?![^()]*\))", chunk)             # commas inside brackets do not split
        items += [p.strip(" .;") for p in parts if p.strip(" .;")]
    return [i[0].lower() + i[1:] if i[0].isalpha() and not i[1:2].isupper() else i for i in items]


EQUIPMENT_LINE_RE = re.compile(r"^(?:cheesecloth|(?:kitchen|butcher'?s|cotton) twine|aluminum foil|tin foil|parchment(?: paper)?|plastic wrap|wax paper|"
                               r"(?:(?:metal|wooden|bamboo) (?:or (?:metal|wooden|bamboo) )?)?toothpicks?|(?:wooden |bamboo |metal )?skewers?|paper towels?|butcher'?s paper|"
                               r"(?:canning\s+jars?)|(?:disposable\s+)?(?:aluminum|foil)\s+(?:pans?|trays?)|(?:(?:fist[- ]size[d]?\s+)?(?:(?:chunks?|pieces?|chips?)(?:\s+of)?\s+)?(?:an?\s+)?(?:(?:medium|large|small|light|heavy)\s+)?"
                               r"(?:smoking\s+wood|(?:apple|oak|cherry|pecan|hickory|mesquite|maple)\s*wood|hickory|mesquite|(?:wood|oak|cherry|apple)\s+(?:chunks?|chips?)|(?:lump\s+)?charcoal|briquettes?|wood(?!\s*ears?)|(?:(?:cedar|wood|grilling)\s+)+planks?)))\b(?!-)", re.I)
# ("hickory-smoked bacon" is food: the hyphen after the word rules the wood out)
SALT_AND_PEPPER_RE = re.compile(r"^((?:kosher |sea |fine |flaky |coarse )?salt)\s+and\s+((?:freshly |fresh )?(?:ground |cracked )?(?:black |white )?pepper)(?:,?\s+(?:to taste|as needed))?$", re.I)
# "1/4 teaspoon salt and freshly ground black pepper": two different ingredients, never one entry (the salt keeps the quantity)
OVERRIDES_FILENAME = "external_line_overrides.csv"
SERVINGS_FILENAME = "external_servings_overrides.csv"
IMPLAUSIBLE_KCAL, IMPLAUSIBLE_PROTEIN_G, IMPLAUSIBLE_FAT_G = 1500, 150, 130        # per serving


def divide_nutrition(nut: dict, divisor: float) -> dict:
    """Every numeric figure divided (kcal and grams to whole numbers from 10 up, one decimal below)."""
    return {k: (round(v / divisor) if v / divisor >= 10 else round(v / divisor, 1)) if isinstance(v, (int, float)) else v for k, v in nut.items()}


def meat_inflated_nutrition(nut: dict, servings: int) -> dict:
    fixed = {k: (v / 10 if k in ("fat", "saturated", "protein", "cholesterol") and isinstance(v, (int, float)) else v) for k, v in nut.items()}
    fixed["energy"] = 9 * fixed.get("fat", 0) + 4 * fixed.get("carbs", 0) + 4 * fixed.get("protein", 0)
    return divide_nutrition(fixed, servings)


def load_servings(library_dir: Path) -> dict:
    """external_servings_overrides.csv (next to the registry): url, servings, nutrition, note. For pages with no servings (or a wrong one) whose nutrition
    figures are for the WHOLE recipe. nutrition = whole (divide every figure by the servings) | keep (as printed) | drop (figures not trustworthy) | meat10 (meat figures are 10x too big: fat, saturated, protein, cholesterol /10, then all /servings) | a number
    (divide every figure by that number)."""
    path = library_dir / SERVINGS_FILENAME
    table: dict[str, dict] = {}
    if path.exists():
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                table[row["url"].strip()] = row
    return table


def line_key(raw: str) -> str:
    return " ".join(raw.replace("\xa0", " ").split()).lower()


def load_overrides(library_dir: Path) -> dict:
    """external_line_overrides.csv (next to the registry): hand-written answers for one-off ingredient lines the parser
    can't read. Columns: raw_line, kind (ingredient | cookware | drop | note | substitution | sub_recipe | rewrite), name, match_as (the master entry), us_quantity,
    metric_quantity (blank = same as US). Several rows with the same raw_line give several ingredients.
    kind "rewrite": name is the same line in words the parser can read (its amounts are parsed as usual); match_as only if it must be forced."""
    path = library_dir / OVERRIDES_FILENAME
    table: dict[str, list] = {}
    if path.exists():
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                table.setdefault(line_key(row["raw_line"]), []).append(row)
    return table


@dataclass
class Context:
    resolver: Resolver
    overrides: dict = field(default_factory=dict)
    servings: dict = field(default_factory=dict)
    page_cookware: list = field(default_factory=list)       # equipment found among the ingredient lines of the page being aligned
    sub_recipe_id: object = None                            # url -> family id of a linked recipe in the registry (None: not one of ours)
    sub_recipe_ingredients: object = None                   # family id -> its ingredient ids, or None while it is not aligned yet
    page_sub_ids: list = field(default_factory=list)        # ingredient ids inherited from the page's sub-recipes (None = not aligned yet)
    review: dict = field(default_factory=lambda: {"optional": [], "substitutions": [], "dropped_prep": [], "split_lines": [], "unknown_units": Counter(),
                                                  "unmapped_categories": Counter(), "no_servings": [], "twins": 0, "sub_recipes": []})


FROM_ABOVE_RE = re.compile(r"\bfrom\s+above\b|\(\s*(?:above|below)\s*\)", re.I)


def single_amount_line(ing: dict, units: str) -> dict:
    """A compound amount ("1 tbsp plus 2 tsp") becomes one amount (compound_amounts.py); when that one is rounded,
    the page's amount stays in "weigh_as" for nutrition."""
    res = single_amount(ing["quantity"], ing["name"], units)
    if res:
        page = ing["quantity"]
        ing["quantity"] = res[0]
        if not res[1]:
            ing["weigh_as"] = page
    return ing


# --- a second try for lines that would be left unread -------------------------------------------------------------------------------
# These rewrites are bolder than normalize_raw's, so they are only tried on a line whose name came out as a fragment ("1 4 ½ pound duck"
# -> name "4"), and only kept when every part of the rewritten line can then be read. A line that already works never gets here.
_SIZE = rf"{NUM}(?:\s*-?\s*(?:to|or|-|–)\s*-?\s*{NUM})?"
_SIZE_UNIT = r"(?:ounce|oz|pound|pint|quart|gram|milliliter|ml|kilogram|liter|inch|cup|rib|chop|bone)"
_AMOUNT_UNIT = rf"{NUM}(?:{RANGE_SEP}{NUM})?\s*(?:\(packed\)\s*)?(?:packed\s+)?(?:{PROSE_UNIT}|grams?|g)(?:\s*\([^()]*\))?"
_WORD_NUMBERS = {"one": "1", "two": "2", "three": "3", "four": "4", "six": "6"}
_COLOURS = r"(?:red|yellow|green|orange)"


def _fruit_part(m: re.Match) -> str:
    """'Zest and juice of 2 fresh limes, plus ...' -> '2 limes, zested and juiced, plus ...'."""
    what = m["what"].lower()
    part = " and ".join(w for w, on in (("zested", re.search(r"zest|peel|rind|skin", what)), ("juiced", "juice" in what)) if on)
    n = {"one": "1", "two": "2", "half a": "½", "half an": "½", "one-half of a": "½"}.get(m["n"].lower(), m["n"])
    return f"{n} {'oranges' if m['fruit'].lower() == 'orange' else m['fruit']}, {part}{m['rest']}"


def _pastry_shell(m: re.Match) -> str:
    return f"{m['n'] or 1} ({m['size']}-inch) {m['food']}, {m['adj'].strip().lower()}{m['rest']}"


def _size_bracket(m: re.Match) -> str:
    size = re.sub(r"\s*-?\s*(?:to|or|-|–)\s*-?\s*(?=[\d" + VG + r"])", "- to ", m["size"], count=1)
    return f"{m['n']} ({size}-{m['unit'].lower()}) {m['adj'] or ''}"


SECOND_TRY = [(re.compile(p, re.I), r) for p, r in (
    (r"[\u200b\ufeff]", ""),
    (r"^(?:about\s+)?(?:half|½)\s+of\s+(?:an?\s+)?(?=[\d" + VG + r"])", "½ "),                                       # "½ of a 14-ounce block firm tofu"
    (r"^(?:an?|one)\s+(?=\d)", "1 "),                                                                                   # "A 28-ounce can plum tomatoes"
    (r"^(?=\d+-(?:ounce|milliliter|ml|pound)\b\.?\s+(?:can|bottle|jar|bag|box|package))", "1 "),                        # "750-milliliter bottle Cognac"
    (rf"^(?P<what>[^,(\d{VG}]*?\b(?:juice|zest|zested|peel|peels|rind|rinds|skin)\b[^,(\d{VG}]*?)\s+(?:of|from)\s+(?P<n>{NUM}(?:\s+(?:or|to)\s+{NUM})?|one-half\s+of\s+a|half\s+an?|one|two)\s+"
     r"(?:(?:freshly\s+squeezed|fresh|large|small|medium(?:-size)?|organic|whole|navel|juiced|1)\s+)*(?P<fruit>(?:[a-z]+\s+)?(?:lemon|lime|orange|tangerine|pomelo|grapefruit)s?)\b(?P<rest>.*)$", _fruit_part),   # "Juice of 1 blood orange"
    (r"^((?:" + NUM + r")\s+(?:(?:small|medium|large)\s+)?orange),\s*", r"\1s, "),                                        # "1 orange, peeled and diced": 'orange' alone is read as a colour
    (r"^(?:an?\s+|1\s+)?(?:large\s+)?(?:bouquet\s+garni|herb\s+bouquet|herb\s+bundle|sachet(?=\s+of\s+1\s+bay))\s*(?:in\s+cheesecloth\s+)?(?:consisting\s+of|made\s+(?:of|with)|of|:)\s*", "1 bouquet garni, "),
    (rf"^(?:(?P<n>{NUM})\s+)?(?P<adj>(?:(?:an?|fully|partly|half-cooked|prepared|unbaked|baked|deep|single)\s+)+)(?P<size>{_SIZE})-inch\s+(?P<food>[^,(]+)(?P<rest>.*)$", _pastry_shell),   # "1 fully baked 9-inch tart crust"
    (r"\s+plus\s+(?=(?:some|a\s+little|a\s+pinch|enough|salt|oil|butter|soft|softened|about|up\s+to|leaves)\b)", ", plus "),
    (r"\b(ginger|crumbs|whites|yolks)\s+from\s+", r"\1, from "),                                                        # "1 tablespoon grated fresh ginger from a 2-inch piece"
    (rf"^(?P<n>{NUM})(?!\s*[{VG}])\s+(?P<adj>(?:(?:boneless|ripe|live|trimmed|soft|fresh)\s+)?)(?P<size>{_SIZE})[\s-]*(?P<unit>{_SIZE_UNIT})s?\b\.?(?:-(?:thick|long|round))?[\s-]+(?=[a-z])", _size_bracket),   # "1 4 ½ pound duck"
    (rf"^({NUM})\s+({NUM}\s*-?by-?\s*{NUM}(?:\s*-?by-?\s*{NUM})?)-?\s?inch\s+", r"\1 (\2-inch) "),                    # "12 1-by-3-inch strips dulse"
    (r"\b100[ -]percent\s+", ""),
    (r"\b(\d{1,2})[ -]percent\b", r"\1%"),                                                                             # "2 percent milk"
    (rf"^({_AMOUNT_UNIT})\s*/\s*(?:about\s+)?{NUM}\s*(?:\([^()]*\)\s*)?[a-z]+\s+", r"\1 "),                            # "2 pints/about 4 cups cherry tomatoes"
    (rf"^({_AMOUNT_UNIT}),?\s+less\s+(?={NUM}\s)", r"\1 minus "),                                                       # "½ cup less 1 tablespoon cider vinegar"
    (rf"^({_AMOUNT_UNIT}),?\s+plus\s+({'|'.join(_WORD_NUMBERS)})\b(?!-)", lambda m: f"{m[1]} plus {_WORD_NUMBERS[m[2].lower()]}"),
    (rf"^({_AMOUNT_UNIT}),?\s+plus\s+({NUM})-?\s*(?:{RANGE_SEP}{NUM})?\s*-?({PROSE_UNIT})(?!s\b)(?:\s*\([^()]*\))?,?\s*(?=[a-z])", r"\1 plus \2 \3 "),   # "3 tablespoons, plus ¼-cup, olive oil"; a range keeps its low end
    (rf"^({_AMOUNT_UNIT}),?\s+minus\s+({NUM})\s*({PROSE_UNIT}),\s*", r"\1 minus \2 \3 "),
    (rf"^({_AMOUNT_UNIT}),?\s+plus\s+(?:(?:an?|1|one)\s+)?(?:generous\s+)?(?:pinch|dash|splash|few\s+extra\s+drops)(?:\s+of)?,?\s+", r"\1 "),   # "1 teaspoon plus 1 pinch kosher salt"
    (r"[“\"]?\b(?:tipo\s+)?00[”\"]?(?:\s+(?:fine\s+)?italian(?:-style)?(?:\s+bread)?)?(?:\s+flour)?(?=\s+(?:or|flour)\b|,|$)(?:\s+flour)?", "tipo 00 flour"),
    (r"[“”]", ""),
    (rf"^({NUM})\s+({_COLOURS})(?:,\s+({NUM})\s+({_COLOURS}))?\s+and\s+({NUM})\s+({_COLOURS})\s+bell\s+peppers?(.*)$",   # "1 red and 1 yellow bell pepper, diced"
     lambda m: "\n".join(f"{n} {c} bell pepper{m[7]}" for n, c in ((m[1], m[2]), (m[3], m[4]), (m[5], m[6])) if n)),
    (rf"^({NUM}\s[^,(\n]*?)(?<!spoons)(?<!spoon)\s+and\s+({NUM}\s[^\n]+)$", r"\1" + "\n" + r"\2"),                                           # "2 large eggs and 1 egg yolk"
    (r"\s+in\s+(?=(?:\d+|one)\s+(?:thin\s+|equal\s+|thick\s+)?(?:pieces?|slices?|portions?)\b)", ", in "),
    (r"(?<![,\n])\s+(?=(?:soaked|diluted|mixed\s+to|rehydrated|moistened|blanched|toasted\s+in|kneaded|that\s+ha(?:s|ve)\s+been|including|seasoned\s+lightly|"
     r"cut\s+(?:from|into)|to\s+(?:make|equal|yield)|yielding|shaved\s+as|sliced\s+thinly|available\s+in|sometimes\s+referred|squeezed\s+from|reserved\s+from|"
     r"with\s+(?:a\s+(?:good|pocket|thin)|good|at\s+least|bone|skin|spine|core|live|the\s+main|\d+\s+inch)|of\s+the\s+sort|measuring|closely\s+trimmed|tied\s+in|studded)\b)", ", "),
    (rf"^((?:{_AMOUNT_UNIT}|{NUM}(?:\s+(?:large|small|medium|medium-size))?)\s+(?!(?:to|or|and|about|plus)\b)[^,(/\d{VG}]+?)(?<! in)(?<! to)(?<! or)(?<! and)(?<! each)(?<! every)(?<! into)(?<! make)(?<! yield)(?<! from)(?<! plus)(?<! about)\s+(?:about\s+)?{NUM}(?:\s+(?:to|or)\s+{NUM})?\s+(?:large|small|medium|sticks?|cups?|slices|pounds|ounces|bunch|lemons|limes|pears)\b[^,]*", r"\1"),   # "2 cups lemon juice about 12 lemons, chilled"
)]


def _unread(raw: str, ctx: "Context") -> bool:
    """True when some part of the line would come out as a name that is only a fragment (what Resolver.resolve reports as needs_rule)."""
    for part in split_plus_clause(raw):
        if is_optional_line(part):
            continue
        line = parse_line(part)
        if not line.name or EQUIPMENT_LINE_RE.match(line.name):
            continue
        names = [line.name]
        if line.amount is None and re.search(r"\sand\s", line.name) and not FRUIT_SOURCE_RE.match(line.name):
            names = re.split(r"\s+and\s+", line.name)
        elif line.amount is not None and (salt_pepper := SALT_AND_PEPPER_RE.match(line.name)):
            names = list(salt_pepper.groups())
        for name in names:
            line.name = name.strip()
            generic = apply_renames(line)
            if not generic:
                first = ctx.resolver.first_option(line.name, Resolver.split_alternatives(line.name))
                generic = strip_brands(ctx.resolver.split_leading_prep(first)[0])
            clean = Resolver.entry_name(generic)
            if ctx.resolver.known(generic) is None and (BARE_WORDS_RE.fullmatch(clean) or suspicious_name(clean)):
                return True
    return False


def second_try(raw: str, ctx: "Context") -> list[str]:
    """The line itself, or for a line that can't be read its rewritten form (sometimes two lines) if that one can."""
    if not _unread(raw, ctx):
        return [raw]
    text = " ".join(raw.replace("\xa0", " ").split())
    for pattern, new in SECOND_TRY:
        text = pattern.sub(new, text)
        lines = [t.strip() for t in text.split("\n") if t.strip()]
        if lines and not any(_unread(t, ctx) for t in lines):
            return lines
    return [raw]


def build_ingredients(parsed: dict, ctx: Context, recipe_name: str, is_drink: bool = False):
    """(US ingredients, Metric ingredients, optional-line texts, restriction ids or None).
    In a drink recipe the brand names stay in the shown ingredient names; the match is on the generic ingredient either way."""
    lines = []
    optional = []
    override_subs = []
    ctx.page_cookware, ctx.page_sub_ids = [], []
    for section in parsed["ingredient_sections"]:
        for item in section["items"]:
            whole = item["raw"]
            overridden = ctx.overrides.get(line_key(whole))
            texts = [(whole, None)]                                     # (line, the entry it must match or None)
            if overridden:                                              # a hand-written answer for this exact line
                texts = [(row["name"].strip(), (row["match_as"] or "").strip() or None) for row in overridden if row["kind"] == "rewrite"]
                texts = [(t, forced) for text, forced in texts for t in ([text] if forced else second_try(text, ctx))]
                for row in overridden:                                  # ("rewrite": the same line in clearer words, read below like any other)
                    if row["kind"] == "cookware":
                        ctx.page_cookware.append(row["name"].strip())
                    elif row["kind"] == "substitution":                 # name = the ingredient, us/metric_quantity = what can replace it
                        us_text = (row["us_quantity"] or "").strip()
                        override_subs.append(Substitution(main=row["name"].strip(), alts=[(None, us_text)],
                                                          metric_text=(row.get("metric_quantity") or "").strip() or None))
                    elif row["kind"] == "note":                         # not an ingredient: goes to the notes at the top ("Optional or for serving")
                        optional.append(row["name"].strip())
                        ctx.review["optional"].append((recipe_name, row["name"].strip()))
                    elif row["kind"] == "sub_recipe":                  # an unlinked "Shiitake and lotus seed stuffing": match_as = that recipe's family id
                        lines.append((Line(raw=whole, name=row["name"].strip(), fixed_us=(row["us_quantity"] or "").strip(),
                                           fixed_metric=(row.get("metric_quantity") or row["us_quantity"] or "").strip(),
                                           link=f"id:{row['match_as'].strip()}"), None))
                    elif row["kind"] == "ingredient":
                        us_text = (row["us_quantity"] or "").strip()
                        metric_text = (row.get("metric_quantity") or "").strip()
                        lines.append((Line(raw=whole, name=row["name"].strip(), fixed_us=us_text,
                                           fixed_metric=metric_text or us_text), (row["match_as"] or row["name"]).strip()))
                if not texts:
                    continue
            elif re.search(r"\bfrom\s+above\b", whole, re.I):
                continue                                                # a mix made earlier on the page: its parts are listed above
            elif FROM_ABOVE_RE.search(whole) and not re.match(r"^\s*\d", whole) and not item.get("quantity"):
                continue                                                # a back-reference to an earlier line
            elif not (item.get("link") and ctx.sub_recipe_id and ctx.sub_recipe_id(item["link"]) is not None):
                texts = [(t, None) for t in second_try(whole, ctx)]
            for raw, forced in [(part, f) for text, f in texts for part in split_plus_clause(text)]:   # "X, plus 1 tablespoon Y" -> two lines
                if re.match(r"^or\s+\S", raw, re.I) and lines:          # "or 2 medium waxy potatoes": an alternative to the line above
                    lines[-1][0].alts.append(re.sub(r"^or\s+", "", raw, flags=re.I).strip())
                    continue
                if is_optional_line(raw):
                    optional.append(raw.strip())
                    ctx.review["optional"].append((recipe_name, raw.strip()))
                    continue
                line = parse_line(raw)
                line.link = item.get("link")
                if not line.name:
                    continue
                if forced:
                    lines.append((line, forced))
                    continue
                if EQUIPMENT_LINE_RE.match(line.name):                         # "Cheesecloth", "Kitchen twine", "Aluminum foil": cookware, not food
                    ctx.page_cookware.append(line.name.strip())
                    continue
                if line.amount is None and not line.link and re.search(r"\sand\s", line.name) and not FRUIT_SOURCE_RE.match(line.name):   # "Zest and juice of two lemons" is ONE line; "Braised potatoes and carrots (see recipe)" is a linked recipe
                    for piece in re.split(r"\s+and\s+", line.name):             # "salt and pepper" -> two lines
                        lines.append((Line(raw=raw, name=piece.strip(), prep=None), None))
                    ctx.review["split_lines"].append((recipe_name, raw))
                    continue
                salt_pepper = SALT_AND_PEPPER_RE.match(line.name) if line.amount is not None else None
                if salt_pepper:
                    line.name = salt_pepper.group(1)
                    lines.append((line, apply_renames(line)))
                    lines.append((Line(raw=raw, name=salt_pepper.group(2), prep=None), None))
                    continue
                if line.unit and line.unit not in ("tbsp", "tsp", "cup", "oz", "lb", "fl oz", "g", "kg", "ml", "l", "cm", "inch",
                                                   "quart", "pint", "gallon"):
                    ctx.review["unknown_units"][line.unit] += 1
                both = re.match(r"^(\S.*?)\s+and\s+(\d[\d/ ]*\s?(?:" + PROSE_UNIT + r")\b.+)$", line.name, re.I) if line.amount is not None else None
                if both:                                                    # "1 teaspoon juice and 1 teaspoon grated zest from 1 lemon" -> two lines
                    second = parse_line(both.group(2) + (", " + line.prep if line.prep else ""))
                    line.name = both.group(1)
                    lines.append((line, apply_renames(line)))
                    lines.append((second, apply_renames(second)))
                    continue
                lines.append((line, apply_renames(line)))
    us, metric, ids, subs = [], [], [], list(override_subs)
    keep_brand = (lambda n: n) if is_drink else strip_brands
    for line, match_as in lines:
        collapse_package_weight(line)
        pounds_if_large(line)                                           # plain "20 ounces ..." lines too
        prep = fold_prep(line.prep)
        if line.prep and not prep:
            ctx.review["dropped_prep"].append((recipe_name, line.prep))
        # "A or B": the first listed is the ingredient (its restrictions are the recipe's); the rest are optional substitutions
        names = [line.name] if match_as else Resolver.split_alternatives(line.name)
        first = names[0] if match_as else ctx.resolver.first_option(line.name, names)
        if not match_as:                                              # "snipped fresh chives" -> "fresh chives", prep "snipped"
            rest, lead = ctx.resolver.split_leading_prep(first)
            if lead:
                first = rest
                # the parser may already have moved an earlier word to the prep ("peeled and very finely chopped ripe
                # tomatoes": 'peeled'); keep the page's order
                first_prep_word = (prep or "").split(" ")[0].lower()
                raw_low = line.raw.lower()
                before = prep and first_prep_word and 0 <= raw_low.find(first_prep_word) < raw_low.find(lead.split(" ")[0].lower())
                prep = (f"{prep}, {lead}" if before else f"{lead}, {prep}") if prep else lead
        alternatives = [(None, re.sub(r"^other\s+", "", keep_brand(other))) for other in names[1:]]
        for text in line.alts:                                          # "or four 8-ounce bone-in thighs": with its own amount
            alt_line = parse_line(text)
            collapse_package_weight(alt_line)
            pounds_if_large(alt_line)
            alternatives.append((alt_line, keep_brand(Resolver.split_alternatives(alt_line.name)[0])))
        generic = match_as or strip_brands(first)
        shown = first if match_as else keep_brand(first)
        name = f"{shown}, {prep}" if prep else shown
        sub_id = ctx.sub_recipe_id(line.link) if line.link and ctx.sub_recipe_id else None
        if sub_id is not None and (re.search(r"\(see (?:the )?recipe\)", line.raw, re.I) or ctx.resolver.known(generic) is None):  # "1 Three-Bean Chili Filling (see recipe)": the linked recipe's ingredients count
            inherited = ctx.sub_recipe_ingredients(sub_id)
            ids.extend(inherited if inherited is not None else [None])        # not aligned yet: unknown, like an undecided ingredient
            ctx.page_sub_ids.extend(inherited if inherited is not None else [None])
            ctx.review["sub_recipes"].append({"recipe": recipe_name, "line": name, "linked_id": sub_id, "aligned": inherited is not None})
            us.append({"ingredient_id": None, "name": name, "quantity": render_us(line), "sub_recipe_id": sub_id})
            metric.append({"ingredient_id": None, "name": name, "quantity": render_metric(line), "sub_recipe_id": sub_id})
            continue
        ing_id = ctx.resolver.resolve(generic, recipe_name)[0]
        ids.append(ing_id)
        us.append(single_amount_line({"ingredient_id": ing_id, "name": name, "quantity": render_us(line)}, "US"))
        metric.append(single_amount_line({"ingredient_id": ing_id, "name": name, "quantity": render_metric(line)}, "Metric"))
        if alternatives:
            subs.append(Substitution(main=shown, alts=alternatives))
            ctx.review["substitutions"].append((recipe_name, subs[-1].text("US")))
    master = ctx.resolver.master
    violated: set = set()
    unknown = False
    for ing_id in set(ids):
        v = None if ing_id is None else master.violates(ing_id)
        if v is None:
            unknown = True
        else:
            violated |= v
    return us, metric, optional, subs, (None if unknown or not ids else sorted(violated))


def build_notes(parsed: dict, optional: list, subs: list, system: str) -> str | None:
    paragraphs = []
    if total_time_note(parsed):
        paragraphs.append(total_time_note(parsed))
    if optional:
        paragraphs.append("Optional or for serving: " + "; ".join(localize_text(o, system) for o in optional))
    if subs:
        paragraphs.append("Optional substitutions: " + "; ".join(s.text(system) for s in subs))
    extra = parsed.get("extra_sections") or {}
    if extra.get("Notes"):
        paragraphs.append("Notes: " + localize_text(extra["Notes"], system))
    if extra.get("Make-Ahead and Storage"):
        paragraphs.append("Make-ahead and storage: " + localize_text(extra["Make-Ahead and Storage"], system))
    return "\n\n".join(paragraphs) or None


class Aligner:
    """Turns fetched pages into library records on disk. out_dir is where families/ and the ingredient master
    are written; it is the library itself in real use, or a scratch copy while developing the rules (its master
    is then a copy of the library's, so experimental runs never touch the real one)."""

    def __init__(self, library_dir: Path, out_dir: Path, review_path: Path, *, source: str = SOURCE, parse=parse_page):
        """source and parse pick the site: the `source` value its records carry, and the function that reads its pages
        into parse_page()'s shape (nytcooking_scraper.parse_nyt_page for NYT Cooking)."""
        self.out_dir, self.review_path, self.aligned = out_dir, review_path, 0
        self.source, self.parse = source, parse
        source, self.master_path = master_path_for(library_dir), master_path_for(out_dir)
        if self.master_path != source and not self.master_path.exists():
            out_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, self.master_path)
        self.master = IngredientMaster(load_master(self.master_path))
        self._before = json.dumps(self.master.data, sort_keys=True)
        fill_missing_flags(self.master)                       # decided entries get their diet_flags (the master is where the importer reads them); saved by finish()
        self.ctx = Context(Resolver(self.master, source), overrides=load_overrides(library_dir), servings=load_servings(library_dir))
        registry = library_dir / "source_registry.csv"
        url_ids = {}
        if registry.exists():
            with registry.open(newline="", encoding="utf-8") as handle:
                url_ids = {r["url"]: int(r["id"]) for r in csv.DictReader(handle)}

        def linked_ingredients(family_id: int, depth: int = 0, seen: frozenset = frozenset()) -> list | None:
            seen = seen | {family_id}                         # two recipes can link to each other (a sauce and its dish)
            for base in (out_dir, library_dir):
                found = sorted((base / "families" / str(family_id)).glob(f"{family_id}_*.json"))
                if found:
                    rec = json.loads(found[0].read_text(encoding="utf-8"))
                    ids = []
                    for ing in rec.get("ingredients") or []:
                        if ing.get("sub_recipe_id") in seen:
                            continue                                          # already counted further up the chain
                        if ing.get("sub_recipe_id") and depth < 3:            # a sub-recipe of the sub-recipe
                            inner = linked_ingredients(ing["sub_recipe_id"], depth + 1, seen)
                            ids += inner if inner is not None else [None]
                        else:
                            ids.append(ing.get("ingredient_id"))
                    return ids
            return None

        site_numbers = {}                                     # NYT's own recipe number: a link may use an old slug ("178-corn-bread")
        for url, family_id in url_ids.items():
            m = re.search(r"/recipes/(\d+)-", url)
            if m:
                site_numbers[m.group(1)] = family_id

        def sub_recipe_id(url: str) -> int | None:
            if url.startswith("id:"):                         # set by hand in external_line_overrides.csv (kind sub_recipe)
                return int(url[3:])
            url = url.split("?")[0].split("#")[0]
            m = re.search(r"/recipes/(\d+)-", url)
            return url_ids.get(url) or (site_numbers.get(m.group(1)) if m else None)

        self.ctx.sub_recipe_id = sub_recipe_id
        self.ctx.sub_recipe_ingredients = linked_ingredients

    def align(self, row: dict, page: bytes) -> dict:
        """Writes the family's records. Returns {"family_dir", "image_url", "previous_url"} so the caller can fetch the
        thumbnail (a network step, kept out of here so re-aligning saved pages stays offline)."""
        parsed = self.parse(page.decode("utf-8", errors="replace"), row["url"])
        records = align_page(parsed, int(row["id"]), self.ctx, row["url"], source=self.source)
        fdir = self.out_dir / "families" / str(row["id"])
        fdir.mkdir(parents=True, exist_ok=True)
        previous_url = None
        for old in fdir.glob(f"{row['id']}_*.json"):
            try:
                previous_url = json.loads(old.read_text(encoding="utf-8")).get("thumbnail_image_url")
            except (OSError, ValueError):
                pass
        for rec in records:                                  # replace this family's earlier version (the slug may have changed)
            for old in fdir.glob(f"{rec['id']}_*.json"):
                old.unlink()
            (fdir / f"{rec['id']}_{rec['slug']}.json").write_text(json.dumps(rec, indent=2, ensure_ascii=False), encoding="utf-8")
        self.aligned += 1
        return {"family_dir": fdir, "image_url": parsed.get("image_url"), "previous_url": previous_url}

    def finish(self) -> dict:
        if json.dumps(self.master.data, sort_keys=True) != self._before:
            save_master(self.master.data, self.master_path)
        review = build_review(self.ctx, self.aligned)
        self.review_path.write_text(json.dumps(review, indent=2, ensure_ascii=False), encoding="utf-8")
        return review


def align_page(parsed: dict, family_id: int, ctx: Context, source_url: str | None = None, source: str = SOURCE) -> list[dict]:
    """parse_page() output -> [US record, Metric record]."""
    name = parsed["name"]
    tag_ids = tag_ids_for(parsed["categories"], parsed["keywords"], name)
    us_ings, metric_ings, optional, subs, violated = build_ingredients(parsed, ctx, name, is_drink=bool({44, 45} & set(tag_ids)))
    servings = parsed["servings"]
    ruling = ctx.servings.get(parsed["url"])
    if ruling:
        servings = int(ruling["servings"])
        if ruling["nutrition"] == "drop":
            parsed["nutrition"] = None
        elif ruling["nutrition"] == "whole" and parsed["nutrition"]:
            parsed["nutrition"] = divide_nutrition(parsed["nutrition"], servings)
        elif ruling["nutrition"] == "meat10" and parsed["nutrition"]:
            parsed["nutrition"] = meat_inflated_nutrition(parsed["nutrition"], servings)
        elif ruling["nutrition"] not in ("keep", "") and parsed["nutrition"]:
            parsed["nutrition"] = divide_nutrition(parsed["nutrition"], float(ruling["nutrition"]))
    elif not servings:
        servings = 4
        ctx.review["no_servings"].append(name)
    nut = parsed["nutrition"]
    if (nut and not ruling and (parsed["servings"] or 0) > 1
            and ((nut.get("energy") or 0) > IMPLAUSIBLE_KCAL or (nut.get("protein") or 0) > IMPLAUSIBLE_PROTEIN_G or (nut.get("fat") or 0) > IMPLAUSIBLE_FAT_G)):
        ctx.review.setdefault("nutrition_divided", []).append(name)            # impossible per serving: an older post's whole-recipe total (user's ruling)
        parsed["nutrition"] = divide_nutrition(nut, parsed["servings"])
    for cat in parsed["categories"] or []:
        if cat.lower() not in CATEGORY_TAGS and cat.lower() not in UNTAGGED_CATEGORIES:
            ctx.review["unmapped_categories"][cat] += 1
    rating = parsed.get("rating")
    menu_types = recipe_menu_types([i["ingredient_id"] for i in us_ings if not i.get("sub_recipe_id")] + ctx.page_sub_ids, ctx.resolver.master, parsed["nutrition"])       # vegetarian / pescatarian / vegan / paleo from the ingredients, low carb / keto from the nutrition
    equipment = [{"id": None, "name": e, "slug": slugify(e)}
                 for e in split_equipment((parsed.get("extra_sections") or {}).get("Special Equipment")) + ctx.page_cookware]
    slug = slugify(name) or "recipe"
    variants = []
    for position, system in enumerate(("US", "Metric")):
        variant_id = family_id if system == "US" else metric_id(family_id)
        variants.append({
            "id": variant_id,
            "recipe_id": family_id,
            "name": name,
            "slug": slug,
            "source_url": source_url or parsed["url"],
            "canonical_variant_url": None,
            "serving_count": servings,
            "cooking_minutes": active_minutes(parsed),
            "units": system,
            "group_label": "Default",
            "position": position,
            "unit_family_id": 2 if system == "US" else 1,
            "is_pro": None,
            "average_rating": round(rating[0] / 5, 3) if rating else None,
            "rating_count": rating[1] if rating else 0,
            "allowed_type_ids": list(menu_types),
            "violated_restriction_ids": violated,
            "variety_tag_ids": tag_ids,
            "cuisine_tag_ids": [],
            "recipe_category_id": None,
            "kid_friendly": False,
            "cookwares": equipment,
            "ingredients": us_ings if system == "US" else metric_ings,
            "instructions": [{"id": i + 1, "primary_message": localize_text(text, system), "secondary_message": None}
                             for i, text in enumerate(parsed["steps"])],
            "nutrition": parsed["nutrition"],
            "schema_metadata": {"category": parsed["categories"], "cuisine": parsed["cuisines"], "keywords": parsed["keywords"]},
            "sibling_variant_ids": [family_id, metric_id(family_id)],
            "family_dir": f"families/{family_id}/",
            "source": source,
            "backfill_bonus_fields": None,
            "description": localize_text(parsed["description"], system) if parsed["description"] else None,
            "notes": build_notes(parsed, optional, subs, system),
            "author": parsed["authors"],
            "thumbnail_image_url": parsed["image_url"],
        })
    # prep out of the names into a Prep step, citrus juice as fruit counts (the processed library's form); it can change
    # ingredient ids (lemon juice -> lemon), so restrictions and menu types are worked out again from the final lines
    us_rec, metric_rec = prep_records(variants[0], variants[1], ctx.resolver.master.entries)
    ids = [i["ingredient_id"] for i in us_rec["ingredients"] if not i.get("sub_recipe_id")] + ctx.page_sub_ids
    master = ctx.resolver.master
    flags = [None if i is None else master.violates(i) for i in ids]
    violated = None if not ids or any(f is None for f in flags) else sorted(set().union(*flags))
    menu_types = list(recipe_menu_types(ids, master, parsed["nutrition"]))
    for rec in (us_rec, metric_rec):
        rec["violated_restriction_ids"], rec["allowed_type_ids"] = violated, list(menu_types)
    ctx.review["twins"] += 1
    return [us_rec, metric_rec]
