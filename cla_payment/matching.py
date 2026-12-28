"""
À qui appartient un paiement ? Règle : le téléphone OU l'e-mail doit désigner une seule personne.

Le nom ne suffit jamais à reconnaître quelqu'un. Il sert seulement à départager plusieurs personnes qui partagent
les mêmes coordonnées. Aucune dépendance à la base de données.
"""
from dataclasses import dataclass, field

from cla_payment.normalization import normalize_email, normalize_phone, same_name


@dataclass(eq=False)
class Person:
    """Un compte du site, ou une personne inscrite sans compte."""

    name: str
    user_id: int | None = None
    registrations: list = field(default_factory=list)


@dataclass
class Match:
    class Level:
        CERTAIN = "certain"  # téléphone et e-mail
        PROBABLE = "probable"  # un seul des deux
        AMBIGUOUS = "ambiguous"
        UNKNOWN = "unknown"

    level: str
    reason: str
    person: Person | None = None
    candidates: list = field(default_factory=list)


class Directory:
    """Annuaire des personnes par téléphone et par e-mail."""

    def __init__(self):
        self.by_phone = {}
        self.by_email = {}

    def add(self, person, phones=(), emails=()):
        for index, values in (
            (self.by_phone, map(normalize_phone, phones)),
            (self.by_email, map(normalize_email, emails)),
        ):
            for value in values:
                if value and person not in index.setdefault(value, []):
                    index[value].append(person)

    def lookup(self, phone, email):
        return self.by_phone.get(normalize_phone(phone), []), self.by_email.get(normalize_email(email), [])

    def find_same_person(self, name, phone, email):
        """Personne déjà connue avec le même nom et au moins une coordonnée commune."""
        by_phone, by_email = self.lookup(phone, email)
        return next((p for p in [*by_phone, *by_email] if same_name(p.name, name)), None)

    def match(self, name, phone, email):
        by_phone, by_email = self.lookup(phone, email)
        both = [person for person in by_phone if person in by_email]
        if by_phone and by_email and not both:
            return Match(
                Match.Level.AMBIGUOUS,
                f"Le téléphone est celui de {by_phone[0].name}, l'e-mail celui de {by_email[0].name}",
                candidates=[*by_phone, *by_email],
            )
        candidates = both or by_phone or by_email
        if not candidates:
            return Match(Match.Level.UNKNOWN, "Ni ce téléphone ni cet e-mail ne sont connus du site")
        if len(candidates) > 1:
            namesakes = [person for person in candidates if same_name(person.name, name)]
            if len(namesakes) != 1:
                names = ", ".join(person.name for person in candidates)
                return Match(
                    Match.Level.AMBIGUOUS, f"Plusieurs personnes ont ces coordonnées : {names}", candidates=candidates
                )
            candidates = namesakes
        if both:
            return Match(Match.Level.CERTAIN, "Même téléphone et même e-mail", person=candidates[0])
        return Match(
            Match.Level.PROBABLE, "Même téléphone" if by_phone else "Même e-mail", person=candidates[0]
        )
