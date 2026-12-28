"""Mise en forme des coordonnées pour pouvoir les comparer. Aucune dépendance à la base de données."""
import re
import unicodedata
from functools import lru_cache

import phonenumbers

# Un numéro d'outre-mer écrit sans indicatif (0692...) n'est valable que dans sa région
FRENCH_REGIONS = ("FR", "RE", "GP", "MQ", "GF", "YT", "NC", "PF")


@lru_cache(maxsize=20000)
def normalize_phone(raw):
    """
    Numéro au format international (+33612345678), ou "" s'il est illisible.
    Un numéro sans indicatif est considéré comme français.
    """
    raw = (raw or "").strip()
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return ""
    attempts = [(raw, "FR")]
    if not raw.startswith("+"):
        attempts.append(("+" + digits, None))  # indicatif présent mais « + » perdu : 33612345678
        attempts += [(raw, region) for region in FRENCH_REGIONS[1:]]
    possible = ""
    for attempt, region in attempts:
        try:
            number = phonenumbers.parse(attempt, region)
        except phonenumbers.NumberParseException:
            continue
        if phonenumbers.is_valid_number(number):
            return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
        if region == "FR" and phonenumbers.is_possible_number(number):
            # Tranche de numéros trop récente pour la bibliothèque : gardée si aucune autre lecture n'est valable
            possible = phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
    return possible


def normalize_email(raw):
    return re.sub(r"\s+", "", raw or "").lower()


def normalize_text(raw):
    """Minuscules, sans accents ni ponctuation : « Témoin-Le Bref » devient « temoin le bref »."""
    text = unicodedata.normalize("NFKD", raw or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def same_name(first, second):
    """Même personne d'après le nom complet, quel que soit l'ordre nom/prénom : au moins deux mots communs."""
    first, second = set(normalize_text(first).split()), set(normalize_text(second).split())
    return bool(first) and (first == second or len(first & second) >= 2)
