from datetime import timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.db import connections
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cla_auth.models import UserInfos
from cla_payment import services
from cla_payment.csv_reader import (
    CsvError, PaymentRow, decode, guess_mapping, parse_amount, parse_date, read_rows, read_table,
)
from cla_payment.matching import Directory, Match, Person
from cla_payment.models import PaidMark, Payment, PaymentImport, PaymentLog, PaymentSource
from cla_payment.normalization import normalize_email, normalize_phone, same_name
from cla_payment.report import Report, Status, euros
from cla_payment.ticketing import EventTicketing, PartyTicketing
from cla_ticketing.models import DancingParty, DancingPartyRegistration, Event, EventRegistration, EventRegistrationType

DEMO = Path(__file__).parent / "demo"
HEADERS = [
    "Nom de famille", "Prénom", "Mobile phone number", "Email address", "Choisissez votre place",
    "Numéro de chambre ou LILLE", "Date de paiement", "Montant",
]


class NormalizationTest(SimpleTestCase):
    def test_french_phones(self):
        for raw in ("0612345678", "06 12 34 56 78", "06-12-34-56-78", "+33 6 12 34 56 78", "0033612345678",
                    "+33 (0)6 12 34 56 78", "33612345678", "612345678"):
            self.assertEqual(normalize_phone(raw), "+33612345678", raw)

    def test_foreign_and_overseas_phones(self):
        self.assertEqual(normalize_phone("+352 621 123 456"), "+352621123456")
        self.assertEqual(normalize_phone("00352621123456"), "+352621123456")
        self.assertEqual(normalize_phone("+262692123456"), "+262692123456")
        self.assertEqual(normalize_phone("0692123456"), "+262692123456")

    def test_unreadable_phones(self):
        for raw in ("", None, "12", "Non renseigné", "3.36E+10"):
            self.assertEqual(normalize_phone(raw), "", raw)

    def test_email(self):
        self.assertEqual(normalize_email("  Lea.Exemple@Example.COM "), "lea.exemple@example.com")

    def test_same_name(self):
        self.assertTrue(same_name("Zoé TÉMOIN", "temoin zoe"))
        self.assertTrue(same_name("Nils Prototype", "Nils Prototype-Maquette"))
        self.assertFalse(same_name("Nils Prototype", "Nils Maquette"))
        self.assertFalse(same_name("", ""))


class CsvTest(SimpleTestCase):
    def test_lydia_columns(self):
        mapping = guess_mapping(HEADERS)
        self.assertEqual(mapping["ticket_type"], "Choisissez votre place")
        self.assertEqual(mapping["last_name"], "Nom de famille")
        self.assertEqual(mapping["paid_on"], "Date de paiement")
        self.assertNotIn("Numéro de chambre ou LILLE", mapping.values())

    def test_other_titles_and_previous_choice(self):
        headers = ["Nom", "Prénom", "Portable", "Adresse e-mail", "Quel tarif ?", "Allergies", "Date", "Montant (€)"]
        mapping = guess_mapping(headers)
        self.assertEqual(
            (mapping["phone"], mapping["email"], mapping["ticket_type"], mapping["amount"]),
            ("Portable", "Adresse e-mail", "Quel tarif ?", "Montant (€)"),
        )
        self.assertEqual(guess_mapping(headers, {"ticket_type": "Allergies"})["ticket_type"], "Allergies")

    def test_amounts_and_dates(self):
        for raw, expected in (("8.00", "8"), ("8,50 €", "8.5"), ("1 234,50", "1234.5"), ("1,234.50", "1234.5")):
            self.assertEqual(parse_amount(raw), Decimal(expected), raw)
        for raw in ("", "abc", "NaN"):
            self.assertIsNone(parse_amount(raw))
        # Le jour avant le mois
        self.assertEqual(timezone.localtime(parse_date("10/09/2026 19:01:12")).strftime("%Y-%m-%d %H:%M:%S"), "2026-09-10 19:01:12")
        self.assertIsNone(parse_date("hier"))

    def test_separator_and_encoding(self):
        text = decode("Nom;Prénom;E-mail;Montant\nExemple;Léa;lea@example.com;8,00\nTotal;;;\n".encode("cp1252"))
        headers, _ = read_table(text)
        mapping = guess_mapping(headers)
        with self.assertRaises(CsvError):  # montant absent
            read_rows(text, mapping)
        rows = read_rows(text.replace("Total;;;\n", ";;;8,00\n"), mapping)
        self.assertEqual([(row.first_name, row.amount) for row in rows], [("Léa", Decimal("8"))])

    def test_unusable_files(self):
        for data in (b"", b"Nom,Montant\n", b"PK\x03\x04\x00\x00"):
            with self.assertRaises(CsvError):
                read_table(decode(data))
        with self.assertRaises(CsvError):  # ni téléphone ni e-mail
            read_rows("Nom,Montant\nExemple,8\n", {"last_name": "Nom", "amount": "Montant"})


class MatchingTest(SimpleTestCase):
    def setUp(self):
        self.lea, self.tom = Person("Léa Exemple", user_id=1), Person("Tom Essai", user_id=2)
        self.directory = Directory()
        self.directory.add(self.lea, phones=["0612345678"], emails=["lea@example.com", "lea@ecole.example.com"])
        self.directory.add(self.tom, phones=["0687654321"], emails=["tom@example.com"])

    def assertMatch(self, match, level, person=None):
        self.assertEqual((match.level, match.person), (level, person))

    def test_both_identifiers(self):
        self.assertMatch(self.directory.match("", "+33612345678", "LEA@example.com"), Match.Level.CERTAIN, self.lea)

    def test_one_identifier_is_enough(self):
        self.assertMatch(self.directory.match("", "+33612345678", "x@example.com"), Match.Level.PROBABLE, self.lea)
        self.assertMatch(self.directory.match("", "", "lea@ecole.example.com"), Match.Level.PROBABLE, self.lea)

    def test_contradiction(self):
        match = self.directory.match("Léa Exemple", "+33612345678", "tom@example.com")
        self.assertMatch(match, Match.Level.AMBIGUOUS)
        self.assertEqual(match.candidates, [self.lea, self.tom])

    def test_shared_contact(self):
        brother = Person("Luc Exemple", user_id=3)
        self.directory.add(brother, phones=["0612345678"])
        self.assertMatch(self.directory.match("", "+33612345678", ""), Match.Level.AMBIGUOUS)
        # L'e-mail, ou à défaut le nom, départage ceux qui partagent le même numéro
        self.assertMatch(self.directory.match("", "+33612345678", "lea@example.com"), Match.Level.CERTAIN, self.lea)
        self.assertMatch(self.directory.match("Exemple Luc", "+33612345678", ""), Match.Level.PROBABLE, brother)

    def test_name_alone_is_never_enough(self):
        self.assertMatch(self.directory.match("Léa Exemple", "+33611111111", "x@example.com"), Match.Level.UNKNOWN)


def create_user(first_name, last_name, phone, **fields):
    username = f"{first_name}.{last_name}".lower()
    # Avec un mot de passe : sans, le site demande d'abord d'en choisir un
    user = User.objects.create_user(
        password="motdepasse", username=username, first_name=first_name, last_name=last_name, email=f"{username}@example.com", **fields
    )
    UserInfos.objects.create(
        user=user, email_school=f"{username}@ecole.example.com", phone=phone, cursus="G1", promo=2029,
        birthdate="2004-01-01",
    )
    return user


def dates(start):
    return {
        "event_starts_on": start, "event_ends_on": start + timedelta(hours=5),
        "registration_starts_on": start - timedelta(days=9), "registration_ends_on": start - timedelta(days=8),
    }


class EventTrackingTest(TestCase):
    """Billetterie d'événement : tarifs libres, inscriptions avec ou sans compte."""

    def setUp(self):
        self.event = Event.objects.create(
            name="Gala", slug="gala", organizer="BDE", allow_non_contributor_registration=True,
            **dates(timezone.now() + timedelta(days=10)),
        )
        self.ticketing = EventTicketing(self.event)
        self.place = EventRegistrationType.objects.create(event=self.event, name="Dîner", price=25)
        self.source = PaymentSource.objects.create(event=self.event, name="Billetterie Lydia")
        self.organizer = create_user("olivia", "orga", "0600000001")
        self.lea = create_user("Lea", "Exemple", "0612345678")

    def register(self, user=None, **fields):
        if user:
            fields = {"first_name": user.first_name, "last_name": user.last_name, "email": user.email, "phone": user.infos.phone, **fields}
        return EventRegistration.objects.create(
            event=self.event, user=user, student_status="contributor" if user else "non_contributor",
            **{"type": self.place, **fields},
        )

    @staticmethod
    def row(name="Lea Exemple", phone="+33612345678", email="lea.exemple@example.com", amount="25", place="Dîner", minute=0):
        first_name, last_name = name.split(" ", 1)
        paid_on = parse_date(f"10/09/2026 19:{minute:02d}:00")
        return PaymentRow(last_name, first_name, phone, email, place, Decimal(amount), paid_on)

    def sync(self, *rows, source=None):
        stats = services.sync_payments(source or self.source, list(rows))
        services.update_paid_marks(self.ticketing)
        return stats

    def line(self, registration):
        return Report(self.ticketing).line_of_registration(registration.pk)

    def assertPaid(self, registration, expected):
        registration.refresh_from_db()
        self.assertIs(registration.paid, expected)

    def test_payment_validates_registration(self):
        registration = self.register(self.lea)
        self.assertEqual(self.line(registration).status, Status.MISSING)
        self.sync(self.row())
        self.assertEqual(self.line(registration).status, Status.PAID)
        self.assertPaid(registration, True)

    def test_same_file_twice(self):
        registration = self.register(self.lea)
        # Deux lignes strictement identiques sont deux places différentes
        rows = [self.row(), self.row(), self.row(minute=5)]
        self.assertEqual(self.sync(*rows)["new"], 3)
        stats = self.sync(*reversed(rows))
        self.assertEqual((stats["new"], stats["known"], stats["removed"]), (0, 3, 0))
        self.assertEqual(Payment.objects.count(), 3)
        self.assertEqual(Report(self.ticketing).total, Decimal(75))
        self.assertPaid(registration, True)

    def test_corrected_name_is_the_same_payment(self):
        self.sync(self.row())
        self.assertEqual(self.sync(self.row(name="Léa EXEMPLE"))["new"], 0)
        self.assertEqual(Payment.objects.get().last_name, "EXEMPLE")

    def test_payment_removed_then_restored(self):
        registration = self.register(self.lea)
        other = self.row("Paul Fictif", "+33611111111", "paul@example.com")
        self.sync(self.row(), other)
        self.assertEqual(self.sync(other)["removed"], 1)
        self.assertEqual(self.line(registration).status, Status.CHECK)
        self.assertEqual(Report(self.ticketing).total, Decimal(25))
        self.assertPaid(registration, False)
        self.assertEqual(self.sync(self.row(), other)["restored"], 1)
        self.assertPaid(registration, True)

    def test_paid_ticked_by_hand_is_kept(self):
        registration = self.register(self.lea, paid=True)
        line = self.line(registration)
        self.assertEqual((line.status, line.outside_lydia), (Status.PAID, True))
        self.sync(self.row())
        self.sync(self.row("Paul Fictif", "+33611111111", "paul@example.com"))
        self.assertPaid(registration, True)

    def test_paid_unticked_by_hand_stays_unticked(self):
        registration = self.register(self.lea)
        self.sync(self.row())
        EventRegistration.objects.update(paid=False)
        self.sync(self.row())
        self.assertPaid(registration, False)

    def test_wrong_amount(self):
        registration = self.register(self.lea)
        self.sync(self.row(amount="20"))
        line = self.line(registration)
        self.assertEqual((line.status, line.reason), (Status.CHECK, "20 € payés au lieu de 25 €"))
        self.assertPaid(registration, False)
        services.decide(self.ticketing, line.payment, self.organizer, "accept_amount", registration)
        self.assertEqual(self.line(registration).status, Status.PAID)
        self.assertPaid(registration, True)
        services.decide(self.ticketing, line.payment, self.organizer, "reset")
        self.assertEqual(self.line(registration).status, Status.CHECK)
        self.assertPaid(registration, False)

    def test_unknown_price_is_not_compared(self):
        registration = self.register(self.lea, type=None)
        self.sync(self.row(amount="3"))
        self.assertEqual(self.line(registration).status, Status.PAID)

    def test_several_payments_settle_one_place(self):
        registration = self.register(self.lea)
        self.sync(self.row(amount="40", place="Dîner et bus"), self.row(minute=3))
        self.assertEqual(self.line(registration).payment.amount, Decimal(25))
        report = Report(self.ticketing)
        self.assertEqual((report.counts[Status.PAID], report.counts[Status.UNLINKED]), (1, 1))
        self.assertEqual({t["name"]: t["count"] for t in report.ticket_types}, {"Dîner": 1, "Dîner et bus": 1})

    def test_registration_without_account(self):
        registration = self.register(first_name="Tom", last_name="Essai", email="tom@example.com", phone="06 87 65 43 21")
        self.sync(self.row("Tom Essai", "+33687654321", "autre@example.com"))
        self.assertEqual(self.line(registration).status, Status.PAID)

    def test_registration_of_a_friend_with_shared_contact(self):
        """Tom s'est inscrit avec le numéro de Léa : le nom départage, chacun a son paiement."""
        lea = self.register(self.lea)
        tom = self.register(first_name="Tom", last_name="Essai", email="tom@example.com", phone="0612345678")
        self.sync(self.row(), self.row("Tom Essai", email="x@example.com", minute=2))
        self.assertEqual([self.line(r).status for r in (lea, tom)], [Status.PAID, Status.PAID])
        self.assertEqual(self.line(tom).payment.first_name, "Tom")

    def test_place_paid_for_another_registered_student(self):
        """Le nom sur le paiement est celui d'un autre inscrit : proposé, jamais associé tout seul."""
        paul = create_user("Paul", "Fictif", "0699999999")
        lea, paul = self.register(self.lea), self.register(paul)
        self.sync(self.row("Paul Fictif"))
        self.assertEqual(self.line(lea).status, Status.MISSING)
        self.assertEqual(self.line(paul).status, Status.CHECK)
        payment = Payment.objects.get()
        line = Report(self.ticketing).line_of_payment(payment.pk)
        self.assertEqual((line.status, line.suggestions), (Status.UNLINKED, [paul]))
        self.assertPaid(paul, False)
        services.decide(self.ticketing, payment, self.organizer, "assign", paul)
        self.assertEqual(self.line(paul).status, Status.PAID)
        self.assertPaid(paul, True)
        self.sync(self.row("Paul Fictif"))  # la décision survit à un nouvel import
        self.assertEqual(self.line(paul).status, Status.PAID)

    def test_payment_without_registration(self):
        self.sync(self.row())
        line = Report(self.ticketing).lines[0]
        self.assertEqual((line.status, line.reason), (Status.UNLINKED, "Lea Exemple a un compte sur le site, mais pas d'inscription ici"))

    def test_deleted_registration_frees_the_payment(self):
        registration = self.register(self.lea)
        self.sync(self.row("Paul Fictif", "+33611111111", "paul@example.com"))
        services.decide(self.ticketing, Payment.objects.get(), self.organizer, "assign", registration)
        registration.delete()
        self.assertEqual(Report(self.ticketing).lines[0].status, Status.UNLINKED)

    def test_two_lydia_ticketings(self):
        other = PaymentSource.objects.create(event=self.event, name="Non cotisants")
        self.sync(self.row())
        self.assertEqual(self.sync(self.row(minute=8), source=other)["removed"], 0)
        self.assertEqual(Report(self.ticketing).total, Decimal(50))

    def test_search(self):
        registration = self.register(self.lea)
        report = Report(self.ticketing)
        for query in ("lea", "exemple léa", "06 12 34", "0612345678", "+33612345678", "lea.exemple@"):
            self.assertEqual([line.registration for line in report.filter(query)], [registration], query)
        for query in ("hugo", "0699", "x@example.com"):
            self.assertEqual(report.filter(query), [], query)

    def test_personal_data_is_erased(self):
        registration = self.register(self.lea)
        self.sync(self.row(), self.row("Paul Fictif", "+33611111111", "paul@example.com"))
        self.assertEqual(services.erase_personal_data(), 0)
        Event.objects.update(**dates(timezone.now() - timedelta(days=200)))
        call_command("scheduled_tasks", stdout=StringIO())
        for payment in Payment.objects.all():
            self.assertEqual((payment.last_name, payment.first_name, payment.phone, payment.email), ("", "", "", ""))
        self.event.refresh_from_db()
        self.assertEqual(self.line(registration).status, Status.PAID)
        self.assertEqual(Report(self.ticketing).total, Decimal(50))
        self.assertPaid(registration, True)
        with self.assertRaises(CsvError):
            services.create_draft(self.ticketing, self.organizer, "x.csv", (DEMO / "lydia-1.csv").read_bytes(), self.source.pk)

    def test_euros(self):
        self.assertEqual((euros(Decimal("8")), euros(Decimal("8.5"))), ("8 €", "8,50 €"))


@override_settings(ENVIRONMENT_LABEL="Test")
class PartyPagesTest(TestCase):
    """Parcours complet sur la fausse soirée de démonstration."""

    def setUp(self):
        call_command("demo_paiements", stdout=StringIO())
        self.party = DancingParty.objects.get()
        self.manager = create_user("Marie", "Gestion", "0600000002", is_staff=True)
        self.manager.user_permissions.add(Permission.objects.get(codename="dancingparty_manager"))
        self.party.managers.add(self.manager)
        self.client.force_login(self.manager)

    def url(self, name, *args, kind="soiree"):
        return reverse(f"cla_payment:{name}", args=[kind, self.party.pk, *args])

    def upload(self, name, **data):
        file = SimpleUploadedFile(name, (DEMO / name).read_bytes(), content_type="text/csv")
        return self.client.post(self.url("upload"), {"file": file, **data}, follow=True)

    def confirm(self):
        draft = PaymentImport.objects.get(applied_on__isnull=True)
        return self.client.post(self.url("preview", draft.pk), {"action": "confirm"}, follow=True)

    def statuses(self, **kwargs):
        report = Report(PartyTicketing(self.party), **kwargs)
        return {line.registration.first_name: line.status for line in report.lines if line.registration}

    def test_import_and_reimport(self):
        response = self.upload("lydia-1.csv")
        self.assertContains(response, "Importer 10 paiements")
        self.assertContains(response, "Numéro de chambre ou LILLE")
        self.assertEqual(Payment.objects.count(), 0)  # rien avant la confirmation
        self.assertContains(self.confirm(), "10 paiements importés")
        self.assertEqual(PaymentImport.objects.get().content, "")
        self.assertEqual(self.statuses(), {
            "Léa": Status.PAID, "Tom": Status.CHECK, "Hugo": Status.MISSING, "Inès": Status.CHECK,
            "Paul": Status.PAID, "Zoé": Status.PAID, "Manon": Status.CHECK, "Nils": Status.PAID,
            "Chloé": Status.PAID, "Rémi": Status.CHECK, "Eva": Status.PAID, "Sacha": Status.STAFF,
        })
        self.assertContains(self.client.get(self.url("dashboard"), {"q": "zoe"}), "validé par Olivia Organisatrice")

        source = PaymentSource.objects.get()
        self.assertContains(self.upload("lydia-2.csv", source=source.pk), "Importer 10 paiements")
        self.confirm()
        statuses = self.statuses()
        self.assertEqual((statuses["Eva"], statuses["Hugo"]), (Status.CHECK, Status.PAID))
        self.assertEqual(PaymentSource.objects.count(), 1)
        self.assertEqual(PaymentLog.objects.count(), 2)

    def test_same_file_in_another_ticketing_is_reported(self):
        self.upload("lydia-1.csv")
        self.confirm()
        response = self.upload("lydia-1.csv", source="new", source_name="Doublon")
        self.assertContains(response, "existent déjà dans")
        draft = PaymentImport.objects.get(applied_on__isnull=True)
        self.client.post(self.url("preview", draft.pk), {"action": "cancel"})
        self.assertEqual(PaymentSource.objects.count(), 1)

    def test_remove_import(self):
        self.upload("lydia-1.csv")
        self.confirm()
        source = PaymentSource.objects.get()
        tom = DancingPartyRegistration.objects.get(first_name="Tom")
        payment = Payment.objects.get(first_name="Tom")
        self.client.post(self.url("payment", payment.pk), {"action": "assign", "registration": tom.pk})
        ticked = PaidMark.objects.count()
        self.assertGreater(ticked, 1)
        url = self.url("remove", source.pk)
        self.assertContains(self.client.get(self.url("dashboard")), url)

        # La page de confirmation annonce le résultat sans rien modifier
        response = self.client.get(url)
        self.assertContains(response, "Retirer 10 paiements")
        self.assertEqual((response.context["stats"]["unmarked"], response.context["stats"]["decisions"]), (ticked, 1))
        self.assertEqual((Payment.objects.count(), PaidMark.objects.count()), (10, ticked))

        with patch.object(connections["default"].features, "can_defer_constraint_checks", False):  # comme MySQL
            self.assertContains(self.client.post(url, follow=True), "retiré : 10 paiements")
        for model in (PaymentSource, PaymentImport, Payment, PaidMark):
            self.assertEqual(model.objects.count(), 0, model)
        # Seule Zoé, cochée à la main, reste payée ; les inscriptions sont toutes là
        paid = self.party.registrations.filter(paid=True).values_list("first_name", flat=True)
        self.assertEqual(list(paid), ["Zoé"])
        self.assertEqual(self.party.registrations.count(), 12)
        self.assertContains(self.client.get(self.url("history")), "retiré : 10 paiements")

        self.assertContains(self.client.post(url, follow=True), "existe plus")  # double clic
        self.upload("lydia-1.csv")
        self.assertContains(self.confirm(), "10 paiements importés")

    def test_remove_one_of_two_ticketings(self):
        self.upload("lydia-1.csv")
        self.confirm()
        ticked = PaidMark.objects.count()
        other = PaymentSource.objects.create(party=self.party, name="Erreur", synced_on=timezone.now())
        services.sync_payments(other, [PaymentRow("Inconnu", "Max", "", "max@example.com", "", Decimal(8), None)])
        self.assertContains(self.client.get(self.url("dashboard")), "Retirer « Erreur »")
        self.client.post(self.url("remove", other.pk))
        self.assertEqual((Payment.objects.count(), PaidMark.objects.count()), (10, ticked))

    def test_no_removal_once_erased(self):
        self.upload("lydia-1.csv")
        self.confirm()
        PaymentSource.objects.update(erased_on=timezone.now())
        self.client.post(self.url("remove", PaymentSource.objects.get().pk))
        self.assertEqual(Payment.objects.count(), 10)

    def test_change_columns(self):
        self.upload("lydia-1.csv")
        draft = PaymentImport.objects.get()
        response = self.client.post(
            self.url("preview", draft.pk), {"action": "columns", "phone": "Mobile phone number"}, follow=True
        )
        self.assertContains(response, "Indiquez la colonne qui contient le montant.")
        self.confirm()
        self.assertEqual(Payment.objects.count(), 0)

    def test_guest_is_suggested_then_assigned(self):
        self.upload("lydia-1.csv")
        self.confirm()
        payment = Payment.objects.get(first_name="Tom")
        tom = DancingPartyRegistration.objects.get(first_name="Tom")
        self.assertContains(self.client.get(self.url("dashboard"), {"status": "unlinked"}), "Sans doute la place de")
        self.assertContains(self.client.get(self.url("registration", tom.pk)), "Paiements possibles pour cette place")
        self.client.post(self.url("payment", payment.pk), {"action": "assign", "registration": tom.pk})
        self.assertEqual(self.statuses()["Tom"], Status.PAID)
        tom.refresh_from_db()
        self.assertTrue(tom.paid)
        self.assertContains(self.client.get(self.url("history")), "associé à l&#x27;inscription de ESSAI Tom")

    def test_registrations_and_payments_are_not_mixed(self):
        self.upload("lydia-1.csv")
        self.confirm()
        response = self.client.get(self.url("dashboard"))
        self.assertTrue(all(line.registration for line in response.context["page"]))
        self.assertEqual(len(response.context["page"]), 12)
        response = self.client.get(self.url("dashboard"), {"status": "unlinked"})
        self.assertEqual(
            [(line.payment.first_name, line.group) for line in response.context["page"]],
            [("Rémi", "Une proposition à confirmer"), ("Tom", "Une proposition à confirmer"),
             ("Manon", "Une proposition à confirmer"), ("Sarah", "Inscription à trouver")],
        )
        # Une recherche trouve aussi les paiements sans inscrit
        self.assertContains(self.client.get(self.url("dashboard"), {"q": "sarah"}), "INCONNUE Sarah")

    def test_file_of_another_event_is_reported(self):
        DancingPartyRegistration.objects.all().delete()
        self.assertContains(self.upload("lydia-1.csv"), "Est-ce bien la billetterie Lydia de cet événement")

    def test_every_page_opens(self):
        self.assertContains(self.client.get(self.url("dashboard")), "Aucun fichier Lydia importé")
        self.upload("lydia-1.csv")
        self.confirm()
        for status in ("", *Status.LABELS):
            for partial in ("", "1"):
                response = self.client.get(self.url("dashboard"), {"status": status, "partial": partial})
                self.assertEqual(response.status_code, 200)
        for registration in self.party.registrations.all():
            self.assertEqual(self.client.get(self.url("registration", registration.pk)).status_code, 200)
        for payment in Payment.objects.all():
            self.assertContains(self.client.get(self.url("payment", payment.pk), {"q": "tom"}), "Sur Lydia")
        self.assertContains(
            self.client.get(reverse("admin:cla_ticketing_dancingparty_change", args=[self.party.pk])), self.url("dashboard")
        )

    def test_bad_uploads(self):
        self.assertContains(self.client.post(self.url("upload"), follow=True), "Choisissez le fichier CSV")
        file = SimpleUploadedFile("photo.csv", b"\x00\x01")
        self.assertContains(self.client.post(self.url("upload"), {"file": file}, follow=True), "pas un CSV")
        self.assertEqual(PaymentSource.objects.count(), 0)

    def test_deletion_on_mysql(self):
        """MySQL (préprod, prod) : Django vide les liens avant de supprimer. SQLite ne le fait pas, on l'imite ici."""
        self.upload("lydia-1.csv")
        self.confirm()
        with patch.object(connections["default"].features, "can_defer_constraint_checks", False):
            marks = PaidMark.objects.count()
            PaidMark.objects.first().party_registration.delete()
            self.assertEqual(PaidMark.objects.count(), marks - 1)
            self.assertEqual(Payment.objects.count(), 10)
            call_command("demo_paiements", stdout=StringIO())  # remplace la fausse soirée et ses imports
        self.assertEqual(DancingParty.objects.count(), 1)
        for model in (PaymentSource, PaymentImport, Payment, PaidMark, PaymentLog):
            self.assertEqual(model.objects.count(), 0, model)

    def test_old_drafts_are_deleted(self):
        self.upload("lydia-1.csv")
        PaymentImport.objects.update(created_on=timezone.now() - timedelta(days=2))
        services.purge_drafts()
        self.assertEqual((PaymentImport.objects.count(), PaymentSource.objects.count()), (0, 0))

    def test_access(self):
        self.upload("lydia-1.csv")
        self.confirm()
        payment = Payment.objects.first()
        registration = self.party.registrations.first()
        pages = [
            self.url("dashboard"), self.url("history"), self.url("payment", payment.pk),
            self.url("registration", registration.pk), self.url("remove", payment.source_id),
        ]
        # Administrateur d'une autre soirée seulement
        other = create_user("Autre", "Asso", "0600000003", is_staff=True)
        other.user_permissions.add(Permission.objects.get(codename="dancingparty_manager"))
        other_party = DancingParty.objects.create(name="Autre", slug="autre", organizer="X", **dates(timezone.now()))
        other_party.managers.add(other)
        self.client.force_login(other)
        for page in pages:
            self.assertEqual(self.client.get(page).status_code, 403, page)
        self.assertEqual(self.client.post(self.url("upload")).status_code, 403)
        self.assertEqual(self.client.post(self.url("payment", payment.pk), {"action": "dismiss"}).status_code, 403)
        # Par l'adresse de sa propre soirée, il n'atteint pas les paiements de la première
        for name, pk in (("payment", payment.pk), ("registration", registration.pk)):
            url = reverse(f"cla_payment:{name}", args=["soiree", other_party.pk, pk])
            self.assertEqual(self.client.get(url).status_code, 404)
        url = reverse("cla_payment:payment", args=["soiree", other_party.pk, payment.pk])
        self.assertEqual(self.client.post(url, {"action": "dismiss"}).status_code, 404)
        self.assertEqual(self.client.post(self.url("remove", payment.source_id)).status_code, 403)
        self.client.post(reverse("cla_payment:remove", args=["soiree", other_party.pk, payment.source_id]))
        self.assertEqual(Payment.objects.count(), 10)

        self.client.force_login(create_user("Simple", "Etudiant", "0600000004"))
        self.assertEqual(self.client.get(pages[0]).status_code, 302)
        self.client.logout()
        self.assertEqual(self.client.get(pages[0]).status_code, 302)

    def test_hidden_registrations(self):
        DancingPartyRegistration.objects.filter(first_name="Hugo").update(debug=True)
        hugo = DancingPartyRegistration.objects.get(first_name="Hugo")
        self.assertNotContains(self.client.get(self.url("dashboard")), "FACTICE")
        self.assertEqual(self.client.get(self.url("registration", hugo.pk)).status_code, 404)
        self.manager.user_permissions.add(Permission.objects.get(codename="dancingparty_secretsauce"))
        self.assertContains(self.client.get(self.url("dashboard")), "FACTICE")

    def test_demo_is_refused_in_production(self):
        with override_settings(ENVIRONMENT_LABEL=""), self.assertRaises(CommandError):
            call_command("demo_paiements")
        call_command("demo_paiements", "--supprimer", stdout=StringIO())
        self.assertFalse(User.objects.filter(username__startswith="demo-").exists())
