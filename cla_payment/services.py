"""Tout ce qui modifie la base : imports, décisions des organisateurs, case « A payé », effacement des données."""
import hashlib
from collections import Counter
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from cla_payment import csv_reader
from cla_payment.models import PaidMark, Payment, PaymentImport, PaymentLog, PaymentSource
from cla_payment.normalization import normalize_email, normalize_phone, normalize_text
from cla_payment.report import Report, euros
from cla_payment.ticketing import EventTicketing, PartyTicketing, Ticketing

DRAFT_LIFETIME = timedelta(hours=24)


def log(ticketing, user, message):
    PaymentLog.objects.create(**ticketing.link, user=user, message=message)


# --- Imports ---------------------------------------------------------------------------------------------------

def fingerprint(row):
    """
    Identifie un paiement d'un fichier à l'autre. Le nom n'en fait pas partie : il peut être corrigé sur Lydia
    sans que ce soit un nouveau paiement.
    """
    parts = [
        normalize_phone(row.phone) or row.phone, normalize_email(row.email), normalize_text(row.ticket_type),
        str(row.amount), row.paid_on.isoformat() if row.paid_on else row.raw_date,
    ]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


@transaction.atomic
def sync_payments(source, rows):
    """
    Remplace l'état connu d'une billetterie Lydia par la liste complète de ses paiements, d'où qu'elle vienne
    (CSV aujourd'hui, API demain). Les paiements déjà connus et leurs décisions sont conservés ; ceux qui ne sont
    plus dans la liste sont gardés mais ne comptent plus.
    """
    PaymentSource.objects.select_for_update().get(pk=source.pk)  # deux imports simultanés passent l'un après l'autre
    now = timezone.now()
    known = {(payment.fingerprint, payment.occurrence): payment for payment in source.payments.all()}
    occurrences, created, seen, restored = Counter(), [], [], 0
    for row in rows:
        key = fingerprint(row)
        occurrences[key] += 1
        payment = known.pop((key, occurrences[key]), None)
        is_new = payment is None
        if is_new:
            payment = Payment(source=source, fingerprint=key, occurrence=occurrences[key])
        elif payment.removed_on:
            restored += 1
        for name in ("last_name", "first_name", "phone", "email", "ticket_type", "amount", "paid_on"):
            setattr(payment, name, getattr(row, name))
        payment.removed_on = None
        (created if is_new else seen).append(payment)

    gone = [payment for payment in known.values() if payment.removed_on is None]
    for payment in gone:
        payment.removed_on = now
    Payment.objects.bulk_create(created)
    Payment.objects.bulk_update(
        seen, ["last_name", "first_name", "phone", "email", "ticket_type", "removed_on"], batch_size=200
    )
    Payment.objects.bulk_update(gone, ["removed_on"], batch_size=200)
    source.synced_on = now
    source.save(update_fields=["synced_on"])
    return {
        "rows": len(rows),
        "total": str(sum(row.amount for row in rows)),
        "new": len(created),
        "known": len(seen) - restored,
        "restored": restored,
        "removed": len(gone),
    }


def create_draft(ticketing, user, file_name, data, source_id=None, source_name=""):
    """Première étape de l'import : le fichier est lu et gardé en attente de confirmation."""
    text = csv_reader.decode(data)
    headers, _ = csv_reader.read_table(text)
    purge_drafts()
    sources = PaymentSource.objects.filter(**ticketing.link)
    source = sources.filter(pk=source_id).first() if source_id else None
    if source is None:
        name = source_name.strip()[:100] or "Billetterie Lydia"
        source = sources.filter(name__iexact=name).first() or PaymentSource.objects.create(**ticketing.link, name=name)
    if source.erased_on:
        raise csv_reader.CsvError("Les coordonnées de cet événement ont été effacées : il n'est plus possible d'importer.")
    return PaymentImport.objects.create(
        source=source, created_by=user, file_name=file_name[:255], content=text,
        column_mapping=csv_reader.guess_mapping(headers, source.column_mapping),
    )


def simulate(draft, include_hidden=False):
    """Résultat qu'aurait cet import : il est réellement effectué, puis annulé."""
    rows = csv_reader.read_rows(draft.content, draft.column_mapping)
    with transaction.atomic():
        stats = sync_payments(draft.source, rows)
        report = Report(Ticketing.of(draft.source), include_hidden)
        transaction.set_rollback(True)
    draft.source.refresh_from_db()

    keys = {fingerprint(row) for row in rows}
    duplicate = next(
        (
            other for other in PaymentSource.objects.filter(**Ticketing.of(draft.source).link).exclude(pk=draft.source_id)
            if 2 * len(keys & set(other.payments.values_list("fingerprint", flat=True))) > len(keys)
        ),
        None,
    )
    return rows, stats, report, duplicate


@transaction.atomic
def confirm_draft(draft, user):
    draft = PaymentImport.objects.select_for_update().select_related("source").get(pk=draft.pk)
    if draft.applied_on:
        return draft  # double clic
    ticketing = Ticketing.of(draft.source)
    stats = sync_payments(draft.source, csv_reader.read_rows(draft.content, draft.column_mapping))
    draft.source.column_mapping = draft.column_mapping
    draft.source.save(update_fields=["column_mapping"])
    stats["marked"], stats["unmarked"] = update_paid_marks(ticketing)
    draft.stats, draft.content, draft.applied_on = stats, "", timezone.now()
    draft.save()
    log(
        ticketing, user,
        f"Import de « {draft.file_name} » dans « {draft.source} » : {stats['rows']} paiements, "
        f"dont {stats['new']} nouveaux et {stats['removed']} disparus. "
        f"« A payé » coché pour {stats['marked']} inscriptions, décoché pour {stats['unmarked']}.",
    )
    return draft


def cancel_draft(draft):
    source = draft.source
    draft.delete()
    if source.synced_on is None and not source.imports.exists():
        source.delete()


def purge_drafts():
    """Les imports jamais confirmés contiennent le fichier : ils ne sont pas gardés plus d'une journée."""
    drafts = PaymentImport.objects.filter(applied_on__isnull=True, created_on__lt=timezone.now() - DRAFT_LIFETIME)
    for draft in drafts.select_related("source"):
        cancel_draft(draft)


@transaction.atomic
def remove_source(source):
    """
    Retire une billetterie Lydia importée par erreur, avec ses paiements et les décisions prises dessus.
    « A payé » est décoché pour les inscriptions que seuls ces paiements réglaient.
    """
    ticketing = Ticketing.of(source)
    payments = list(source.payments.all())
    current = [payment for payment in payments if payment.removed_on is None]
    stats = {
        "payments": len(current),
        "total": sum(payment.amount for payment in current),
        "decisions": sum(payment.decision != Payment.Decision.AUTO for payment in payments),
    }
    source.delete()
    _, stats["unmarked"] = update_paid_marks(ticketing)
    return stats


def simulate_removal(source):
    """Résultat qu'aurait ce retrait : il est réellement effectué, puis annulé."""
    with transaction.atomic():
        stats = remove_source(PaymentSource.objects.get(pk=source.pk))
        transaction.set_rollback(True)
    return stats


# --- Case « A payé » -------------------------------------------------------------------------------------------

@transaction.atomic
def update_paid_marks(ticketing):
    """
    Coche « A payé » sur les inscriptions réglées sur Lydia, et la décoche si leur paiement ne compte plus.
    Seules les cases cochées ici (PaidMark) sont décochées ; si un organisateur en décoche une, elle le reste.
    """
    report = Report(ticketing, include_hidden=True)
    field, model = ticketing.registration_field, ticketing.registration_model
    to_mark = [registration.pk for registration in report.registrations_to_mark]
    validated = {line.registration.pk for line in report.lines if report.is_validated(line)}
    outdated = report.marks - validated

    unmarked = model.objects.filter(pk__in=outdated, paid=True).update(paid=False)
    PaidMark.objects.filter(**{f"{field}__in": outdated}).delete()
    model.objects.filter(pk__in=to_mark).update(paid=True)
    PaidMark.objects.bulk_create([PaidMark(**{f"{field}_id": pk}) for pk in to_mark])
    return len(to_mark), unmarked


# --- Décisions des organisateurs -------------------------------------------------------------------------------

@transaction.atomic
def decide(ticketing, payment, user, action, registration=None):
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    label = f"Paiement de {euros(payment.amount)}" + (f" ({payment.ticket_type})" if payment.ticket_type else "")
    if action == "assign":
        payment.decision = Payment.Decision.ASSIGNED
        payment.amount_accepted = False
        message = f"{label} associé à l'inscription de {registration}"
    elif action == "dismiss":
        payment.decision, registration = Payment.Decision.DISMISSED, None
        payment.amount_accepted = False
        message = f"{label} mis de côté"
    elif action == "reset":
        payment.decision, registration = Payment.Decision.AUTO, None
        payment.amount_accepted = False
        message = f"{label} : décision annulée, retour à la recherche automatique"
    elif action == "accept_amount":
        # Le paiement est fixé sur cette inscription : le montant est accepté pour elle, pas pour une autre
        payment.decision = Payment.Decision.ASSIGNED
        payment.amount_accepted = True
        message = f"{label} accepté pour l'inscription de {registration} malgré l'écart de montant"
    else:
        raise ValueError(action)
    setattr(payment, ticketing.registration_field, registration)
    payment.decided_by, payment.decided_on = user, timezone.now()
    payment.save()
    log(ticketing, user, message)
    update_paid_marks(ticketing)
    return message


# --- Effacement des données personnelles -----------------------------------------------------------------------

def erase_personal_data():
    """
    Efface les noms, téléphones et e-mails venant de Lydia, PAYMENT_RETENTION_DAYS jours après l'événement.
    Montants, types de places et associations aux inscriptions sont conservés. Renvoie le nombre de billetteries.
    """
    limit = timezone.now() - timedelta(days=settings.PAYMENT_RETENTION_DAYS)
    sources = PaymentSource.objects.filter(
        Q(event__event_ends_on__lt=limit) | Q(party__event_ends_on__lt=limit), erased_on__isnull=True
    ).select_related("event", "party")
    ticketings = {}
    for source in sources:
        ticketing_class = EventTicketing if source.event_id else PartyTicketing
        ticketings.setdefault((ticketing_class, source.event_id or source.party_id), Ticketing.of(source))
    for ticketing in ticketings.values():
        with transaction.atomic():
            # Sans coordonnées, le rapprochement ne peut plus être recalculé : on fige d'abord son résultat
            for line in Report(ticketing, include_hidden=True).lines:
                if line.registration:
                    Payment.objects.filter(pk__in=[p.pk for p in line.payments]).update(
                        **{"decision": Payment.Decision.ASSIGNED, ticketing.registration_field: line.registration}
                    )
            erased = PaymentSource.objects.filter(**ticketing.link, erased_on__isnull=True)
            payments = list(Payment.objects.filter(source__in=erased))
            for payment in payments:
                payment.last_name = payment.first_name = payment.phone = payment.email = ""
                payment.fingerprint = f"erased-{payment.pk}"  # calculée à partir des coordonnées
            Payment.objects.bulk_update(
                payments, ["last_name", "first_name", "phone", "email", "fingerprint"], batch_size=200
            )
            PaymentImport.objects.filter(source__in=erased, applied_on__isnull=True).delete()
            erased.update(erased_on=timezone.now())
    return len(sources)
