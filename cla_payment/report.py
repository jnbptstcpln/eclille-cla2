"""
Suivi d'un événement : rapproche les paiements des inscriptions et donne un statut à chaque ligne.

Recalculé à chaque affichage, donc toujours à jour des inscriptions et des décisions. Ne modifie rien en base.
"""
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal

from django.contrib.auth.models import User

from cla_payment.matching import Directory, Match, Person
from cla_payment.models import PaidMark, Payment
from cla_payment.normalization import normalize_email, normalize_phone, normalize_text, same_name


class Status:
    PAID = "paid"
    CHECK = "check"
    MISSING = "missing"
    UNLINKED = "unlinked"
    STAFF = "staff"

    LABELS = {
        PAID: "Payé",
        CHECK: "À vérifier",
        MISSING: "Pas payé",
        UNLINKED: "Paiement sans inscrit",
        STAFF: "Staff",
    }
    ICONS = {PAID: "✓", CHECK: "!", MISSING: "✕", UNLINKED: "?", STAFF: "S"}
    # Ordre d'affichage : ce qui demande une action d'abord
    ORDER = (UNLINKED, CHECK, MISSING, PAID, STAFF)


PAYMENT_GROUPS = ("Une proposition à confirmer", "Inscription à trouver", "Mis de côté")


@dataclass(eq=False)
class Line:
    """Une ligne du suivi : une inscription avec ses paiements, ou un paiement sans inscription."""

    status: str
    reason: str
    how: str = ""  # comment le paiement a été relié à l'inscription (page de détail)
    registration: object = None
    payments: list = field(default_factory=list)
    match: Match | None = None
    place: str = ""
    expected: Decimal | None = None
    suggestions: list = field(default_factory=list)  # inscriptions proposées pour ce paiement
    suggested_payments: list = field(default_factory=list)  # paiements proposés pour cette inscription
    amount_mismatch: bool = False
    outside_lydia: bool = False

    @property
    def payment(self):
        return self.payments[0] if self.payments else None

    @property
    def label(self):
        return Status.LABELS[self.status]

    @property
    def icon(self):
        return Status.ICONS[self.status]

    @property
    def name(self):
        return str(self.registration) if self.registration else self.payment.full_name

    @property
    def place_label(self):
        return self.place or (self.payment.ticket_type if self.payment else "") or "Place non précisée"

    @property
    def paid_amount(self):
        return sum((payment.amount for payment in self.payments), Decimal(0))

    @property
    def other_payer_name(self):
        """Nom indiqué sur Lydia, s'il n'est pas celui de l'inscrit (simple information)."""
        if self.registration:
            for payment in self.payments:
                name = f"{payment.first_name} {payment.last_name}".strip()
                if name and not same_name(name, registration_name(self.registration)):
                    return name
        return ""

    @property
    def group(self):
        """Paiement sans inscrit : ce qu'il reste à faire, dans l'ordre de PAYMENT_GROUPS."""
        if self.payment.decision == Payment.Decision.DISMISSED:
            return "Mis de côté"
        return "Une proposition à confirmer" if self.suggestions else "Inscription à trouver"

    def matches_search(self, query):
        words = normalize_text(query).split()
        if not words:
            return True
        contacts = [self.registration] if self.registration else []
        contacts += self.payments
        names = " ".join(normalize_text(f"{c.first_name} {c.last_name}") for c in contacts)
        if all(word in names for word in words):
            return True
        if "@" in query or "." in query:
            return any(normalize_email(query) in normalize_email(c.email) for c in contacts)
        digits = "".join(words)
        if digits.isdigit() and len(digits) >= 4:
            wanted = normalize_phone(query) or digits
            for contact in contacts:
                phone = normalize_phone(contact.phone)
                national = "0" + phone[3:] if phone.startswith("+33") else phone
                if wanted in phone or digits in national:
                    return True
            return False
        return any(query.strip().lower() in normalize_email(c.email) for c in contacts)


def registration_name(registration):
    return f"{registration.first_name} {registration.last_name}"


class Report:
    def __init__(self, ticketing, include_hidden=False):
        self.ticketing = ticketing
        self.registrations = list(ticketing.registrations(include_hidden))
        payments = list(
            Payment.objects.filter(**{f"source__{key}": value for key, value in ticketing.link.items()})
            .select_related("source", "decided_by")
            .order_by("paid_on", "pk")
        )
        self.payments = [payment for payment in payments if payment.removed_on is None]
        self.removed_payments = [payment for payment in payments if payment.removed_on is not None]
        self.marks = {
            getattr(mark, f"{ticketing.registration_field}_id")
            for mark in PaidMark.objects.filter(
                **{f"{ticketing.registration_field}__in": [r.pk for r in self.registrations]}
            )
        }
        self._person_of = {}
        self._matches = {}
        self.directory = self._build_directory()
        self.lines = self._build_lines()

    # --- Rapprochement -----------------------------------------------------------------------------------------

    def _build_directory(self):
        directory, by_user = Directory(), {}
        if self.payments or self.removed_payments:
            for pk, first_name, last_name, email, email_school, phone in User.objects.values_list(
                "pk", "first_name", "last_name", "email", "infos__email_school", "infos__phone"
            ):
                by_user[pk] = Person(f"{first_name} {last_name}", user_id=pk)
                directory.add(by_user[pk], phones=[phone], emails=[email, email_school])
        for registration in self.registrations:
            name = registration_name(registration)
            if registration.user_id:
                person = by_user.setdefault(registration.user_id, Person(name, user_id=registration.user_id))
            else:
                # Inscrit sans compte. S'il en a un (même nom, même téléphone ou e-mail), c'est la même personne.
                person = directory.find_same_person(name, registration.phone, registration.email) or Person(name)
            directory.add(person, phones=[registration.phone], emails=[registration.email])
            person.registrations.append(registration)
            self._person_of[registration.pk] = person
        return directory

    def match(self, payment):
        if payment not in self._matches:
            self._matches[payment] = self.directory.match(
                f"{payment.first_name} {payment.last_name}", payment.phone, payment.email
            )
        return self._matches[payment]

    def person_of(self, registration):
        return self._person_of[registration.pk]

    def _name_matches(self, payment, registration):
        return same_name(f"{payment.first_name} {payment.last_name}", registration_name(registration))

    def _other_holder(self, payment, person):
        """
        Inscriptions au nom écrit sur le paiement, quand ce n'est pas celui de la personne reconnue :
        sur Lydia, on paie pour un ami avec ses propres coordonnées, mais en indiquant le nom de l'ami.
        """
        if person and same_name(f"{payment.first_name} {payment.last_name}", person.name):
            return []
        return [
            r for r in self.registrations if self.person_of(r) is not person and self._name_matches(payment, r)
        ]

    def _allocate(self):
        """Répartit les paiements : {inscription: [paiements]}, et ceux qui restent."""
        known = {registration.pk: registration for registration in self.registrations}
        settled, left, by_person = {}, [], {}
        for payment in self.payments:
            if payment.decision == Payment.Decision.DISMISSED:
                left.append(payment)
            elif payment.assigned_registration_id:
                if payment.assigned_registration_id in known:
                    settled.setdefault(payment.assigned_registration_id, []).append(payment)
                else:
                    left.append(payment)  # inscription masquée à cet utilisateur
            else:
                person = self.match(payment).person
                if person is None or self._other_holder(payment, person):
                    left.append(payment)
                else:
                    by_person.setdefault(person, []).append(payment)

        for person, payments in by_person.items():
            waiting = [r for r in person.registrations if r.pk not in settled]
            payments.sort(key=lambda p: not same_name(f"{p.first_name} {p.last_name}", person.name))
            # D'abord les montants exacts, puis ce qui reste (montant différent ou tarif inconnu)
            for exact in (True, False):
                for registration in list(waiting):
                    expected = self.ticketing.expected_amount(registration)
                    payment = next((p for p in payments if not exact or p.amount == expected), None)
                    if payment:
                        settled[registration.pk] = [payment]
                        payments.remove(payment)
                        waiting.remove(registration)
            left += payments
        return settled, left

    def _suggest(self, payment, settled):
        """Inscriptions auxquelles ce paiement pourrait correspondre, la plus probable en premier."""
        match = self.match(payment)
        free = [r for r in self.registrations if r.pk not in settled]
        same = [r for r in free if self._name_matches(payment, r)]
        guests = [
            r for r in free
            if match.person and match.person.user_id and self.ticketing.guarantor_id(r) == match.person.user_id
        ]
        # Le bon montant d'abord quand la personne est garante de plusieurs inscrits
        guests.sort(key=lambda r: self.ticketing.expected_amount(r) != payment.amount)
        sharing = [r for person in match.candidates for r in person.registrations if r in free]
        return list(dict.fromkeys([*same, *guests, *sharing]))

    # --- Statuts -----------------------------------------------------------------------------------------------

    def _build_lines(self):
        settled, left = self._allocate()
        unlinked, suggested_for = [], {}
        for payment in sorted(left, key=lambda p: (normalize_text(p.full_name), p.pk)):
            line = self._payment_line(payment, settled)
            unlinked.append(line)
            for registration in line.suggestions:
                suggested_for.setdefault(registration.pk, []).append(payment)

        removed = {}
        for payment in self.removed_payments:
            registration_ids = [payment.assigned_registration_id]
            if not payment.assigned_registration_id and self.match(payment).person:
                registration_ids = [r.pk for r in self.match(payment).person.registrations]
            for registration_id in registration_ids:
                removed.setdefault(registration_id, []).append(payment)

        lines = unlinked + [
            self._registration_line(
                registration, settled.get(registration.pk, []),
                suggested_for.get(registration.pk, []), removed.get(registration.pk, []),
            )
            for registration in self.registrations
        ]
        return sorted(lines, key=lambda line: Status.ORDER.index(line.status))

    def _payment_line(self, payment, settled):
        match = self.match(payment)
        line = Line(Status.UNLINKED, match.reason, payments=[payment], match=match)
        if payment.decision == Payment.Decision.DISMISSED:
            line.reason = "Mis de côté par un organisateur"
            return line
        line.suggestions = self._suggest(payment, settled)
        if payment.source.erased_on:
            line.reason = "Coordonnées effacées"
        elif match.person and match.person.registrations:
            if line.suggestions:
                line.reason = f"Payé par {match.person.name}"
            elif all(r.pk in settled for r in match.person.registrations):
                line.reason = f"{match.person.name} a déjà payé sa place, ce paiement est en plus"
            else:
                line.reason = f"Payé par {match.person.name}, sans doute pour quelqu'un d'autre"
        elif match.person:
            line.reason = f"{match.person.name} a un compte sur le site, mais pas d'inscription ici"
        return line

    def _registration_line(self, registration, payments, suggested, removed):
        line = Line(
            Status.MISSING, "Rien reçu sur Lydia", registration=registration, payments=payments,
            place=self.ticketing.place_label(registration), expected=self.ticketing.expected_amount(registration),
        )
        if payments:
            line.match = self.match(payments[0])
            line.status = Status.PAID
            line.reason, line.how = f"{euros(line.paid_amount)} sur Lydia", line.match.reason
            if payments[0].assigned_registration_id:
                by_hand = payments[0].decided_on is not None  # sinon figé lors de l'effacement des coordonnées
                line.how = "Associé par un organisateur" if by_hand else "Associé automatiquement"
            line.amount_mismatch = line.expected is not None and line.paid_amount != line.expected
            if line.amount_mismatch:
                if any(payment.amount_accepted for payment in payments):
                    line.reason += ", montant accepté par un organisateur"
                else:
                    line.status = Status.CHECK
                    line.reason = f"{euros(line.paid_amount)} payés au lieu de {euros(line.expected)}"
        elif registration.paid and registration.pk not in self.marks:
            line.status, line.reason, line.outside_lydia = Status.PAID, "Payé hors Lydia", True
        elif suggested:
            line.status, line.reason = Status.CHECK, "Un paiement Lydia est peut-être pour cette place"
            line.suggested_payments = suggested
        elif removed:
            line.status, line.reason = Status.CHECK, "Paiement disparu du dernier fichier Lydia (remboursé ?)"
        elif self.ticketing.is_staff(registration):
            line.status, line.reason = Status.STAFF, "Pas de place à payer"
        elif line.expected == 0:
            line.status, line.reason = Status.PAID, "Place gratuite"
        return line

    # --- Synthèse ----------------------------------------------------------------------------------------------

    def is_validated(self, line):
        """Inscription réglée par un paiement Lydia : « A payé » doit être coché."""
        return bool(line.registration and line.payments and line.status == Status.PAID)

    @property
    def registrations_to_mark(self):
        return [
            line.registration for line in self.lines
            if self.is_validated(line) and not line.registration.paid and line.registration.pk not in self.marks
        ]

    @property
    def counts(self):
        return Counter(line.status for line in self.lines)

    @property
    def total(self):
        return sum((payment.amount for payment in self.payments), Decimal(0))

    @property
    def ticket_types(self):
        """Types de places achetés, tels qu'écrits sur Lydia, du plus vendu au moins vendu."""
        types = {}
        for payment in self.payments:
            entry = types.setdefault(payment.ticket_type or "Place non précisée", {"count": 0, "total": Decimal(0)})
            entry["count"] += 1
            entry["total"] += payment.amount
        largest = max((entry["count"] for entry in types.values()), default=1)
        return [
            {"name": name, "percent": round(100 * entry["count"] / largest), **entry}
            for name, entry in sorted(types.items(), key=lambda item: -item[1]["count"])
        ]

    @property
    def place_types(self):
        """Types de places des inscrits, tels qu'ils sont nommés sur le site."""
        return sorted({line.place for line in self.lines if line.registration})

    @property
    def mostly_unlinked(self):
        """La plupart des paiements ne correspondent à aucun inscrit : sans doute le fichier d'un autre événement."""
        return self.counts[Status.UNLINKED] > max(4, len(self.payments) // 2)

    def filter(self, query="", status="", place=""):
        return [
            line for line in self.lines
            if (not status or line.status == status)
            and (not place or place == line.place)
            and line.matches_search(query)
        ]

    def line_of_registration(self, pk):
        return next((line for line in self.lines if line.registration and line.registration.pk == pk), None)

    def line_of_payment(self, pk):
        return next((line for line in self.lines if any(payment.pk == pk for payment in line.payments)), None)


def euros(amount):
    text = f"{amount:,.2f}".replace(",", "\u00a0").replace(".", ",")
    return f"{text.removesuffix(',00')} €"
