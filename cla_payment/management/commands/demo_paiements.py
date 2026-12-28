from datetime import date, timedelta

from django.conf import settings
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from cla_auth.models import UserInfos
from cla_ticketing.models import DancingParty, DancingPartyRegistration

SLUG = "demo-suivi-paiements"
USERNAME_PREFIX = "demo-paiements-"
Types = DancingPartyRegistration.Types
StudentStatus = DancingPartyRegistration.StudentStatus

# Cotisants : prénom, nom, fin du téléphone (numéros réservés à la fiction), place
CONTRIBUTORS = [
    ("Léa", "Exemple", 1, Types.HARD),
    ("Hugo", "Factice", 2, Types.HARD),
    ("Inès", "Modèle", 3, Types.SOFT),
    ("Paul", "Fictif", 4, Types.HARD),
    ("Zoé", "Témoin", 5, Types.HARD),
    ("Manon", "Maquette", 6, Types.HARD),
    ("Nils", "Prototype", 7, Types.HARD),
    ("Chloé", "Spécimen", 9, Types.HARD),
    ("Rémi", "Échantillon", 10, Types.HARD),
    ("Eva", "Brouillon", 11, Types.SOFT),
]


class Command(BaseCommand):
    help = (
        "Crée une fausse soirée et ses inscrits pour essayer le suivi des paiements avec les fichiers "
        "cla_payment/demo/lydia-1.csv puis lydia-2.csv. Refusé en production."
    )

    def add_arguments(self, parser):
        parser.add_argument("--supprimer", action="store_true", help="Supprime la fausse soirée et ses comptes")

    @transaction.atomic
    def handle(self, *args, **options):
        if not settings.ENVIRONMENT_LABEL:
            raise CommandError("Commande réservée à la préproduction et au développement.")
        DancingParty.objects.filter(slug=SLUG).delete()
        User.objects.filter(username__startswith=USERNAME_PREFIX).delete()
        if options["supprimer"]:
            self.stdout.write("Fausse soirée supprimée.")
            return

        now = timezone.now()
        party = DancingParty.objects.create(
            name="Démo : suivi des paiements", slug=SLUG, organizer="CLA", places=100,
            event_starts_on=now + timedelta(days=30), event_ends_on=now + timedelta(days=30, hours=6),
            registration_starts_on=now - timedelta(days=2), registration_ends_on=now - timedelta(days=1),
        )
        registrations = {}
        for first_name, last_name, number, place in CONTRIBUTORS:
            user = self.create_user(first_name, last_name, number)
            registrations[first_name] = self.register(party, user, type=place)
        # Tom est l'ami de Léa, Sacha fait partie du staff
        DancingPartyRegistration.objects.create(
            dancing_party=party, guarantor=registrations["Léa"].user, student_status=StudentStatus.NON_CONTRIBUTOR,
            first_name="Tom", last_name="Essai", email="tom@example.com", phone="+33639980012",
            birthdate=date(2004, 1, 1), home="Lille", type=Types.HARD,
        )
        self.register(party, self.create_user("Sacha", "Bénévole", 8), is_staff=True, staff_description="Bar")

        # Zoé a payé en liquide : case cochée à la main par Olivia
        zoe = registrations["Zoé"]
        zoe.paid = True
        zoe.save()
        LogEntry.objects.create(
            user=self.create_user("Olivia", "Organisatrice", 20), object_id=str(zoe.pk), object_repr=str(zoe),
            content_type=ContentType.objects.get_for_model(DancingPartyRegistration), action_flag=CHANGE,
            change_message="Registration set to PAID=True",
        )
        self.stdout.write(f"Fausse soirée créée : {reverse('cla_payment:dashboard', args=['soiree', party.pk])}")

    @staticmethod
    def create_user(first_name, last_name, number):
        # Adresse sans accent, comme dans les fichiers de démonstration : lea@example.com
        name = {"Léa": "lea", "Inès": "ines", "Zoé": "zoe", "Chloé": "chloe", "Rémi": "remi"}.get(
            first_name, first_name.lower()
        )
        user = User(
            username=f"{USERNAME_PREFIX}{name}", first_name=first_name, last_name=last_name, email=f"{name}@example.com"
        )
        user.set_unusable_password()  # personne ne peut se connecter avec ces comptes
        user.save()
        UserInfos.objects.create(
            user=user, email_school=f"{name}.demo@example.com", phone=f"06 39 98 00 {number:02d}", cursus="G1",
            promo=date.today().year + 3, birthdate=date(2004, 1, 1),
            activated_on=timezone.now(),  # sinon un mail d'activation part à la création du compte
        )
        return user

    @staticmethod
    def register(party, user, **fields):
        return DancingPartyRegistration.objects.create(
            dancing_party=party, user=user, student_status=StudentStatus.CONTRIBUTOR, first_name=user.first_name,
            last_name=user.last_name, email=user.email, phone=user.infos.phone, birthdate=user.infos.birthdate,
            home="Lille", **fields,
        )
