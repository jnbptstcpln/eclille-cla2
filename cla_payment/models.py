"""
Suivi des paiements Lydia des billetteries.

Le résultat du rapprochement n'est pas enregistré : il est recalculé à chaque affichage (voir report.py)
à partir des paiements, des inscriptions et des décisions prises à la main par les organisateurs.
"""
from django.contrib.auth.models import User
from django.db import models
from django.db.models import Q

from cla_ticketing.models import (
    DancingParty,
    DancingPartyRegistration,
    Event,
    EventRegistration,
)


def exactly_one(first, second):
    return Q(**{f"{first}__isnull": False, f"{second}__isnull": True}) | Q(
        **{f"{first}__isnull": True, f"{second}__isnull": False}
    )


class TicketingLink(models.Model):
    """Rattachement à une billetterie du site : soit un événement, soit une soirée dansante."""

    class Meta:
        abstract = True

    event = models.ForeignKey(Event, on_delete=models.CASCADE, null=True, related_name="+")
    party = models.ForeignKey(DancingParty, on_delete=models.CASCADE, null=True, related_name="+")


class PaymentSource(TicketingLink):
    """Une billetterie Lydia. Un événement peut en avoir plusieurs (cotisants, non cotisants...)."""

    class Meta:
        ordering = ("pk",)
        constraints = [
            models.CheckConstraint(condition=exactly_one("event", "party"), name="payment_source_one_ticketing"),
        ]

    name = models.CharField(max_length=100, verbose_name="Nom de la billetterie Lydia")
    # Correspondance des colonnes validée au dernier import : {"phone": "Mobile phone number", ...}
    column_mapping = models.JSONField(default=dict)
    synced_on = models.DateTimeField(null=True, verbose_name="Dernière synchronisation")
    # Noms, téléphones et e-mails effacés (voir services.erase_personal_data) : plus d'import possible ensuite
    erased_on = models.DateTimeField(null=True)

    def __str__(self):
        return self.name


class PaymentImport(models.Model):
    """Un fichier importé. Tant qu'il n'est pas confirmé, c'est un brouillon qui contient le fichier."""

    class Meta:
        ordering = ("-created_on",)

    source = models.ForeignKey(PaymentSource, on_delete=models.CASCADE, related_name="imports")
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="+")
    created_on = models.DateTimeField(auto_now_add=True)
    file_name = models.CharField(max_length=255)
    # Effacé à la confirmation : le fichier d'origine n'est pas conservé
    content = models.TextField(blank=True)
    column_mapping = models.JSONField(default=dict)
    applied_on = models.DateTimeField(null=True)
    stats = models.JSONField(default=dict)


class Payment(models.Model):
    """Un paiement lu dans l'export Lydia, et la décision éventuelle d'un organisateur à son sujet."""

    class Meta:
        ordering = ("paid_on", "pk")
        constraints = [
            # Une même ligne importée plusieurs fois ne crée qu'un seul paiement
            models.UniqueConstraint(fields=("source", "fingerprint", "occurrence"), name="payment_unique_line"),
        ]

    class Decision(models.TextChoices):
        AUTO = "auto", "Automatique"
        ASSIGNED = "assigned", "Associé à la main"
        DISMISSED = "dismissed", "Laissé non associé"

    source = models.ForeignKey(PaymentSource, on_delete=models.CASCADE, related_name="payments")
    # L'export n'a pas de numéro de transaction : l'empreinte est calculée à partir du contenu de la ligne,
    # et `occurrence` distingue les lignes parfaitement identiques (deux places achetées en même temps).
    fingerprint = models.CharField(max_length=64)
    occurrence = models.PositiveIntegerField(default=1)

    last_name = models.CharField(max_length=150, blank=True)
    first_name = models.CharField(max_length=150, blank=True)
    phone = models.CharField(max_length=50, blank=True)
    email = models.CharField(max_length=254, blank=True)
    ticket_type = models.CharField(max_length=255, blank=True, verbose_name="Type de place")
    amount = models.DecimalField(max_digits=9, decimal_places=2, verbose_name="Montant")
    paid_on = models.DateTimeField(null=True, verbose_name="Date de paiement")
    # Absent du dernier export : paiement remboursé ou supprimé, il ne compte plus
    removed_on = models.DateTimeField(null=True)

    decision = models.CharField(max_length=20, choices=Decision.choices, default=Decision.AUTO)
    event_registration = models.ForeignKey(
        EventRegistration, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    party_registration = models.ForeignKey(
        DancingPartyRegistration, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    amount_accepted = models.BooleanField(default=False, verbose_name="Montant accepté malgré l'écart")
    decided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="+")
    decided_on = models.DateTimeField(null=True)

    @property
    def assigned_registration_id(self):
        """Inscription choisie à la main. None si elle a été supprimée depuis : le paiement redevient automatique."""
        if self.decision == self.Decision.ASSIGNED:
            return self.event_registration_id or self.party_registration_id
        return None

    @property
    def full_name(self):
        return f"{self.last_name.upper()} {self.first_name}".strip() or "Sans nom"

    def __str__(self):
        return f"{self.full_name} - {self.amount} €"


class PaidMark(models.Model):
    """
    Inscription dont la case « A payé » a été cochée par ce module.
    Permet de la décocher si le paiement disparaît, sans jamais toucher aux cases cochées à la main.
    """

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=exactly_one("event_registration", "party_registration"), name="paid_mark_one_registration"
            ),
        ]

    event_registration = models.OneToOneField(
        EventRegistration, on_delete=models.CASCADE, null=True, related_name="+"
    )
    party_registration = models.OneToOneField(
        DancingPartyRegistration, on_delete=models.CASCADE, null=True, related_name="+"
    )
    created_on = models.DateTimeField(auto_now_add=True)


class PaymentLog(TicketingLink):
    """Historique des imports et des décisions prises à la main."""

    class Meta:
        ordering = ("-created_on", "-pk")

    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="+")
    created_on = models.DateTimeField(auto_now_add=True)
    message = models.TextField()
