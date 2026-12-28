"""
Lecture de l'export CSV de Lydia.

Produit des PaymentRow, le format commun à toutes les origines : une future synchronisation par l'API Lydia
n'aura qu'à fournir la même liste, tout le reste du module (rapprochement, stockage, pages) sera inchangé.
"""
import csv
import io
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.utils import timezone

from cla_payment.normalization import normalize_text

MAX_ROWS = 20000

FIELDS = {
    "last_name": "Nom",
    "first_name": "Prénom",
    "phone": "Téléphone",
    "email": "E-mail",
    "ticket_type": "Type de place",
    "paid_on": "Date de paiement",
    "amount": "Montant",
}

# Titres reconnus, sans accents ni majuscules. D'abord le titre exact, puis un mot contenu dans le titre.
EXACT_HEADERS = {
    "last_name": {"nom de famille", "nom", "last name"},
    "first_name": {"prenom", "first name"},
    "phone": {"mobile phone number", "telephone", "numero de telephone", "phone number"},
    "email": {"email address", "email", "e mail", "adresse mail"},
    "ticket_type": {"choisissez votre place", "type de place", "place"},
    "paid_on": {"date de paiement", "payment date"},
    "amount": {"montant", "amount"},
}
HEADER_WORDS = {
    "phone": {"phone", "telephone", "mobile", "portable", "tel"},
    "email": {"email", "mail", "courriel"},
    "amount": {"montant", "amount", "prix"},
    "paid_on": {"date"},
    "ticket_type": {"place", "places", "billet", "ticket", "tarif", "formule"},
}

DATE_FORMATS = (
    "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
)


class CsvError(Exception):
    """Fichier inutilisable. Le message est affiché à l'organisateur."""


@dataclass
class PaymentRow:
    last_name: str
    first_name: str
    phone: str
    email: str
    ticket_type: str
    amount: Decimal
    paid_on: datetime | None
    raw_date: str = ""


def decode(data):
    """Texte du fichier : UTF-8 (format de Lydia), ou l'encodage d'Excel s'il a été réenregistré."""
    if b"\x00" in data:
        raise CsvError("Ce fichier n'est pas un CSV. Exportez la billetterie Lydia au format CSV.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def read_table(text):
    """(titres des colonnes, lignes)"""
    first_line = text.lstrip().split("\n", 1)[0]
    delimiter = max(",;\t", key=first_line.count)
    try:
        lines = [
            [cell.strip() for cell in line]
            for line in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
            if any(cell.strip() for cell in line)
        ]
    except csv.Error:
        raise CsvError("Ce fichier CSV est abîmé et ne peut pas être lu.")
    if len(lines) < 2:
        raise CsvError("Ce fichier ne contient aucun paiement.")
    if len(lines) > MAX_ROWS:
        raise CsvError(f"Ce fichier dépasse {MAX_ROWS} lignes.")
    return lines[0], lines[1:]


def guess_mapping(headers, previous=None):
    """
    Colonne correspondant à chaque information : {"phone": "Mobile phone number", ...}.
    Reprend les choix du dernier import de la même billetterie s'ils existent encore dans le fichier.
    """
    mapping = {field: header for field, header in (previous or {}).items() if field in FIELDS and header in headers}

    def free_headers():
        return [header for header in headers if header and header not in mapping.values()]

    for field, titles in EXACT_HEADERS.items():
        if field not in mapping:
            match = next((h for h in free_headers() if normalize_text(h) in titles), None)
            if match:
                mapping[field] = match
    for field, words in HEADER_WORDS.items():
        if field not in mapping:
            match = next((h for h in free_headers() if words & set(normalize_text(h).split())), None)
            if match:
                mapping[field] = match
    return mapping


def mapping_problem(mapping):
    """Ce qui empêche d'utiliser cette correspondance de colonnes, ou None."""
    if not mapping.get("amount"):
        return "Indiquez la colonne qui contient le montant."
    if not mapping.get("phone") and not mapping.get("email"):
        return "Indiquez la colonne du téléphone ou celle de l'e-mail : sans elles, on ne peut reconnaître personne."
    if len(set(mapping.values())) < len(mapping):
        return "La même colonne est utilisée deux fois."
    return None


def parse_amount(raw):
    """8 / 8.00 / 8,00 € / 1 234,50"""
    text = re.sub(r"[\s€]|EUR", "", raw or "")
    if "," in text and "." in text:
        thousands = "," if text.rfind(".") > text.rfind(",") else "."
        text = text.replace(thousands, "")
    try:
        amount = Decimal(text.replace(",", "."))
        if not amount.is_finite() or abs(amount) >= 1_000_000:
            return None
        return amount.quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def parse_date(raw):
    for date_format in DATE_FORMATS:
        try:
            return timezone.make_aware(datetime.strptime((raw or "").strip(), date_format))
        except ValueError:
            continue
    return None


def read_rows(text, mapping):
    """
    Liste des paiements du fichier. Un montant illisible bloque tout l'import : ignorer la ligne ferait croire
    que ce paiement a disparu.
    """
    problem = mapping_problem(mapping)
    if problem:
        raise CsvError(problem)
    headers, lines = read_table(text)
    positions = {field: headers.index(header) for field, header in mapping.items()}

    rows, unreadable = [], []
    for number, line in enumerate(lines, start=2):
        def value(field, max_length):
            position = positions.get(field)
            return line[position][:max_length] if position is not None and position < len(line) else ""

        amount = parse_amount(value("amount", 50))
        contact = [value("last_name", 150), value("first_name", 150), value("phone", 50), value("email", 254)]
        if not any(contact):
            continue  # ligne de total
        if amount is None:
            unreadable.append(str(number))
            continue
        raw_date = value("paid_on", 50)
        rows.append(PaymentRow(*contact, " ".join(value("ticket_type", 255).split()), amount, parse_date(raw_date), raw_date))

    if unreadable:
        raise CsvError(
            f"Montant illisible à la ligne {', '.join(unreadable[:5])}{'…' if len(unreadable) > 5 else ''}. "
            "Vérifiez la colonne choisie pour le montant."
        )
    if not rows:
        raise CsvError("Ce fichier ne contient aucun paiement.")
    return rows
