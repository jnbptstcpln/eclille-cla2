"""
Accès commun aux deux billetteries du site : événements (Event) et soirées dansantes (DancingParty).
Tout ce qui diffère entre les deux est ici ; le reste du module ne fait pas la différence.
"""
from decimal import Decimal

from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse

from cla_ticketing.models import DancingParty, DancingPartyRegistration, Event, EventRegistration


class Ticketing:
    kind = None
    model = None
    registration_model = None
    link_field = None  # champ de PaymentSource et PaymentLog
    registration_field = None  # champ de Payment et PaidMark
    full_access_permission = None
    manager_permission = None

    def __init__(self, obj):
        self.obj = obj

    @staticmethod
    def get(kind, pk):
        ticketing_class = {EventTicketing.kind: EventTicketing, PartyTicketing.kind: PartyTicketing}.get(kind)
        if ticketing_class is None:
            raise Http404()
        return ticketing_class(get_object_or_404(ticketing_class.model, pk=pk))

    @staticmethod
    def of(source):
        return EventTicketing(source.event) if source.event_id else PartyTicketing(source.party)

    @property
    def link(self):
        return {self.link_field: self.obj}

    def can_manage(self, user):
        """Mêmes règles que les exports d'inscrits : droit global, ou administrateur de cet événement-là."""
        if user.has_perm(self.full_access_permission):
            return True
        return user.has_perm(self.manager_permission) and self.obj.managers.filter(pk=user.pk).exists()

    def can_see_hidden(self, user):
        return False

    def registrations(self, include_hidden=False):
        raise NotImplementedError

    def expected_amount(self, registration):
        """Tarif attendu, ou None si le site ne le connaît pas."""
        price = self.price(registration)
        return None if price is None else Decimal(str(price)).quantize(Decimal("0.01"))

    def is_staff(self, registration):
        return False

    def url(self, name, *args):
        return reverse(f"cla_payment:{name}", args=[self.kind, self.obj.pk, *args])

    @property
    def admin_url(self):
        return reverse(f"admin:cla_ticketing_{self.model._meta.model_name}_change", args=[self.obj.pk])

    @property
    def admin_list_url(self):
        return reverse(f"admin:cla_ticketing_{self.model._meta.model_name}_changelist")

    def registration_admin_url(self, registration):
        url = reverse(f"admin:cla_ticketing_{self.registration_model._meta.model_name}_change", args=[registration.pk])
        return f"{url}?{self.model._meta.model_name}={self.obj.pk}"


class EventTicketing(Ticketing):
    kind = "evenement"
    model = Event
    registration_model = EventRegistration
    link_field = "event"
    registration_field = "event_registration"
    full_access_permission = "cla_ticketing.add_event"
    manager_permission = "cla_ticketing.event_manager"

    def registrations(self, include_hidden=False):
        return self.obj.registrations.select_related("type").order_by("last_name", "first_name", "pk")

    def price(self, registration):
        return registration.type.price if registration.type else None

    def place_label(self, registration):
        return registration.type.name if registration.type else "Place non précisée"

    def guarantor_id(self, registration):
        return None


class PartyTicketing(Ticketing):
    kind = "soiree"
    model = DancingParty
    registration_model = DancingPartyRegistration
    link_field = "party"
    registration_field = "party_registration"
    full_access_permission = "cla_ticketing.add_dancingparty"
    manager_permission = "cla_ticketing.dancingparty_manager"

    def can_see_hidden(self, user):
        return user.has_perm("cla_ticketing.dancingparty_secretsauce")

    def registrations(self, include_hidden=False):
        registrations = self.obj.registrations.select_related("guarantor").order_by("last_name", "first_name", "pk")
        return registrations if include_hidden else registrations.filter(debug=False)

    def price(self, registration):
        return registration.price

    def is_staff(self, registration):
        return registration.is_staff

    def place_label(self, registration):
        if registration.is_staff:
            return "Staff"
        if not registration.type:
            return "Place non précisée"
        return f"{registration.get_student_status_display()} {registration.get_type_display().lower()}"

    def guarantor_id(self, registration):
        return registration.guarantor.pk if registration.guarantor else None
