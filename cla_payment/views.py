"""Pages de suivi des paiements, dans l'admin. Accès : voir Ticketing.can_manage."""
from collections import Counter

from django.contrib import admin, messages
from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.generic import TemplateView, View

from cla_payment import csv_reader, services
from cla_payment.models import Payment, PaymentImport, PaymentLog, PaymentSource
from cla_payment.normalization import normalize_text
from cla_payment.report import PAYMENT_GROUPS, Report, Status, euros
from cla_payment.ticketing import Ticketing

MAX_FILE_SIZE = 2 * 1024 * 1024
PAGE_SIZE = 100


class TrackingView(View):
    """Vérifie que l'utilisateur gère bien cet événement-là, pour toutes les pages du module."""

    ticketing: Ticketing = None

    def dispatch(self, request, *args, **kwargs):
        self.ticketing = Ticketing.get(kwargs["kind"], kwargs["pk"])
        if not self.ticketing.can_manage(request.user):
            raise PermissionDenied()
        response = super().dispatch(request, *args, **kwargs)
        response["Cache-Control"] = "no-store, private"  # données personnelles
        return response

    def get_report(self):
        return Report(self.ticketing, include_hidden=self.ticketing.can_see_hidden(self.request.user))

    def redirect_to(self, name, *args):
        return redirect(self.ticketing.url(name, *args))


class TrackingPage(TrackingView, TemplateView):
    title = ""

    def get_context_data(self, **kwargs):
        return {
            **admin.site.each_context(self.request),
            **super().get_context_data(**kwargs),
            "is_nav_sidebar_enabled": False,
            "title": self.title,
            "ticketing": self.ticketing,
            "event": self.ticketing.obj,
            "opts": self.ticketing.model._meta,
            "dashboard_url": self.ticketing.url("dashboard"),
        }


def decorate(ticketing, lines):
    """Ajoute aux lignes affichées ce qui demande une requête : l'adresse du détail et l'auteur du « A payé »."""
    outside = {line.registration.pk: line for line in lines if line.outside_lydia}
    if outside:
        entries = (
            LogEntry.objects.filter(
                content_type=ContentType.objects.get_for_model(ticketing.registration_model),
                object_id__in=[str(pk) for pk in outside],
            )
            # « PAID=True » : bouton de la liste et écran de validation ; « A pay... » : formulaire de l'admin
            .filter(Q(change_message__contains="PAID=True") | Q(change_message__contains='"A pay'))
            .select_related("user").order_by("action_time")
        )
        for entry in entries:
            outside[int(entry.object_id)].marked_by = entry.user.get_full_name() or entry.user.username
    for line in lines:
        if line.registration:
            line.url = ticketing.url("registration", line.registration.pk)
        else:
            line.url = ticketing.url("payment", line.payment.pk)
    return lines


class DashboardView(TrackingPage):
    title = "Suivi des paiements"

    def get_template_names(self):
        # Recherche en direct : seule la liste est renvoyée
        if self.request.GET.get("partial"):
            return ["cla_payment/_lines.html"]
        return ["cla_payment/dashboard.html"]

    def get_context_data(self, **kwargs):
        report = self.get_report()
        query = self.request.GET.get("q", "").strip()
        status = self.request.GET.get("status", "")
        status = status if status in Status.LABELS else ""
        place = self.request.GET.get("place", "")
        # Deux listes à ne pas mélanger : les inscrits du site, et les paiements Lydia dont on ne trouve pas l'inscrit
        unlinked = sorted(report.filter(query, Status.UNLINKED), key=lambda line: PAYMENT_GROUPS.index(line.group))
        if status == Status.UNLINKED:
            lines, also_found = unlinked, []
        else:
            lines = [line for line in report.filter(query, status, place) if line.registration]
            also_found = unlinked[:10] if query else []  # une recherche regarde toujours des deux côtés
        page = Paginator(lines, PAGE_SIZE).get_page(self.request.GET.get("page"))
        decorate(self.ticketing, [*page.object_list, *also_found])
        sources = [
            source for source in PaymentSource.objects.filter(**self.ticketing.link) if source.synced_on
        ]
        counts = report.counts
        params = self.request.GET.copy()
        for name in ("page", "partial"):
            params.pop(name, None)
        return {
            **super().get_context_data(**kwargs),
            "report": report,
            "page": page,
            "params": params.urlencode(),
            "query": query,
            "status": status,
            "place": place,
            "also_found": also_found,
            "statuses": [
                {"key": key, "label": Status.LABELS[key], "count": counts[key]}
                for key in (Status.PAID, Status.CHECK, Status.MISSING, Status.STAFF)
                if key != Status.STAFF or counts[key]
            ],
            "unlinked_count": counts[Status.UNLINKED],
            "paid_count": counts[Status.PAID],
            "guest_count": len(report.registrations) - counts[Status.STAFF],
            "sources": sources,
            "last_sync": max((source.synced_on for source in sources), default=None),
            "can_import": not any(source.erased_on for source in sources),
            "to_mark": len(report.registrations_to_mark),
        }


class UploadView(TrackingView):
    http_method_names = ["post"]

    def post(self, request, *args, **kwargs):
        upload = request.FILES.get("file")
        if upload is None:
            messages.error(request, "Choisissez le fichier CSV exporté de Lydia.")
            return self.redirect_to("dashboard")
        if upload.size > MAX_FILE_SIZE:
            messages.error(request, "Ce fichier est trop lourd (2 Mo maximum).")
            return self.redirect_to("dashboard")
        source = request.POST.get("source", "")
        if source == "new" and not request.POST.get("source_name", "").strip():
            messages.error(request, "Donnez un nom à cette autre billetterie Lydia.")
            return self.redirect_to("dashboard")
        try:
            draft = services.create_draft(
                self.ticketing, request.user, upload.name, upload.read(),
                source_id=int(source) if source.isdecimal() else None, source_name=request.POST.get("source_name", ""),
            )
        except csv_reader.CsvError as error:
            messages.error(request, str(error))
            return self.redirect_to("dashboard")
        return self.redirect_to("preview", draft.pk)


class PreviewView(TrackingPage):
    """Résultat de l'import avant confirmation, avec le choix des colonnes."""

    template_name = "cla_payment/preview.html"
    title = "Vérifier l'import"
    draft: PaymentImport = None

    def dispatch(self, request, *args, **kwargs):
        self.draft = PaymentImport.objects.select_related("source").filter(pk=kwargs["import_pk"]).first()
        return super().dispatch(request, *args, **kwargs)

    def check_draft(self):
        """Redirection si ce brouillon n'est plus à confirmer."""
        ticketing = self.ticketing
        if self.draft is None or getattr(self.draft.source, f"{ticketing.link_field}_id") != ticketing.obj.pk:
            messages.warning(self.request, "Cet import n'existe plus. Importez à nouveau le fichier.")
            return self.redirect_to("dashboard")
        if self.draft.applied_on:
            return self.redirect_to("dashboard")
        return None

    def get(self, request, *args, **kwargs):
        return self.check_draft() or super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        response = self.check_draft()
        if response:
            return response
        action = request.POST.get("action")
        if action == "cancel":
            services.cancel_draft(self.draft)
            messages.info(request, "Import annulé, rien n'a été modifié.")
            return self.redirect_to("dashboard")
        if action == "columns":
            headers, _ = csv_reader.read_table(self.draft.content)
            self.draft.column_mapping = {
                field: request.POST[field] for field in csv_reader.FIELDS
                if request.POST.get(field) and request.POST[field] in headers
            }
            self.draft.save(update_fields=["column_mapping"])
            return self.redirect_to("preview", self.draft.pk)
        try:
            draft = services.confirm_draft(self.draft, request.user)
        except csv_reader.CsvError as error:
            messages.error(request, str(error))
            return self.redirect_to("preview", self.draft.pk)
        messages.success(
            request,
            f"{draft.stats['rows']} paiements importés. « A payé » a été coché pour {draft.stats['marked']} inscriptions.",
        )
        return self.redirect_to("dashboard")

    def get_context_data(self, **kwargs):
        headers, lines = csv_reader.read_table(self.draft.content)
        context = {
            **super().get_context_data(**kwargs),
            "draft": self.draft,
            "headers": headers,
            "columns": [
                {"field": field, "label": label, "selected": self.draft.column_mapping.get(field)}
                for field, label in csv_reader.FIELDS.items()
            ],
            "ignored": [header for header in headers if header not in self.draft.column_mapping.values()],
        }
        try:
            rows, stats, report, duplicate = services.simulate(
                self.draft, self.ticketing.can_see_hidden(self.request.user)
            )
        except csv_reader.CsvError as error:
            return {**context, "error": str(error)}
        types = Counter()
        for row in rows:
            types[(row.ticket_type or "Place non précisée", row.amount)] += 1
        counts = report.counts
        return {
            **context,
            "stats": stats,
            "duplicate": duplicate,
            "many_removed": stats["removed"] > max(5, stats["rows"] // 10),
            "types": [
                {"name": name, "amount": amount, "count": count} for (name, amount), count in types.most_common()
            ],
            "undated": sum(row.paid_on is None for row in rows),
            "to_mark": len(report.registrations_to_mark),
            "mostly_unlinked": report.mostly_unlinked,
            "statuses": [
                {"key": key, "label": Status.LABELS[key], "count": counts[key]}
                for key in (Status.PAID, Status.CHECK, Status.MISSING, Status.UNLINKED)
            ],
        }


class RemoveView(TrackingPage):
    """Retrait d'une billetterie Lydia importée par erreur, après confirmation."""

    template_name = "cla_payment/remove.html"
    title = "Retirer un import"

    def get_source(self):
        # Après l'effacement des coordonnées, le fichier ne pourrait plus être réimporté : retrait impossible
        return PaymentSource.objects.filter(
            **self.ticketing.link, pk=self.kwargs["source_pk"], synced_on__isnull=False, erased_on__isnull=True
        ).first()

    def missing(self):
        messages.warning(self.request, "Cet import n'existe plus ou ne peut plus être retiré.")
        return self.redirect_to("dashboard")

    def get(self, request, *args, **kwargs):
        source = self.get_source()
        if source is None:
            return self.missing()
        return self.render_to_response(
            self.get_context_data(source=source, stats=services.simulate_removal(source), **kwargs)
        )

    def post(self, request, *args, **kwargs):
        source = self.get_source()
        if source is None:
            return self.missing()  # double clic
        name = source.name
        stats = services.remove_source(source)
        message = (
            f"Import « {name} » retiré : {stats['payments']} paiements ({euros(stats['total'])}). "
            f"« A payé » décoché pour {stats['unmarked']} inscriptions."
        )
        services.log(self.ticketing, request.user, message)
        messages.success(request, message)
        return self.redirect_to("dashboard")


class DetailPage(TrackingPage):
    """Détail d'une ligne du suivi, et décisions sur ses paiements."""

    template_name = "cla_payment/detail.html"

    def get_line(self, report):
        raise NotImplementedError

    def get_context_data(self, **kwargs):
        report = self.get_report()
        line = self.get_line(report)
        if line is None:
            raise Http404()
        decorate(self.ticketing, [line])
        query = self.request.GET.get("q", "").strip()
        words = normalize_text(query).split()
        found = [
            r for r in report.registrations
            if words and all(word in normalize_text(f"{r.first_name} {r.last_name}") for word in words)
        ][:10]

        def option(registration):
            other = report.line_of_registration(registration.pk)
            return {
                "registration": registration, "place": other.place, "expected": other.expected, "label": other.label,
            }

        # Autres paiements faits avec les mêmes coordonnées
        related = []
        if line.match and line.match.person:
            related = [
                p for p in report.payments
                if p not in line.payments and report.match(p).person is line.match.person
            ]
        elif line.registration:
            person = report.person_of(line.registration)
            related = [p for p in report.payments if report.match(p).person is person]
        return {
            **super().get_context_data(**kwargs),
            "title": line.name,
            "line": line,
            "query": query,
            "suggestions": [option(r) for r in line.suggestions],
            "found": [option(r) for r in found],
            "related": [p for p in related if p not in line.suggested_payments],
            "erased": any(p.source.erased_on for p in line.payments),
            "registration_admin_url": line.registration and self.ticketing.registration_admin_url(line.registration),
        }


class RegistrationView(DetailPage):
    http_method_names = ["get"]

    def get_line(self, report):
        return report.line_of_registration(self.kwargs["registration_pk"])


class PaymentView(DetailPage):
    def get_line(self, report):
        return report.line_of_payment(self.kwargs["payment_pk"])

    def post(self, request, *args, **kwargs):
        payment = get_object_or_404(
            Payment, pk=self.kwargs["payment_pk"], removed_on__isnull=True, source__erased_on__isnull=True,
            **{f"source__{self.ticketing.link_field}": self.ticketing.obj},
        )
        action = request.POST.get("action")
        registration = None
        if action in ("assign", "accept_amount"):
            # Uniquement une inscription de cet événement, et visible par cet utilisateur
            registration_pk = request.POST.get("registration", "")
            registration = get_object_or_404(
                self.ticketing.registrations(self.ticketing.can_see_hidden(request.user)),
                pk=registration_pk if registration_pk.isdecimal() else 0,
            )
        elif action not in ("dismiss", "reset"):
            raise Http404()
        messages.success(request, services.decide(self.ticketing, payment, request.user, action, registration))
        back = request.POST.get("next", "")
        if url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
            return redirect(back)
        return self.redirect_to("dashboard")


class UpdateMarksView(TrackingView):
    http_method_names = ["post"]

    def post(self, request, *args, **kwargs):
        marked, _ = services.update_paid_marks(self.ticketing)
        services.log(self.ticketing, request.user, f"« A payé » coché pour {marked} inscriptions.")
        messages.success(request, f"« A payé » a été coché pour {marked} inscriptions.")
        return self.redirect_to("dashboard")


class HistoryView(TrackingPage):
    template_name = "cla_payment/history.html"
    title = "Historique des paiements"

    def get_context_data(self, **kwargs):
        entries = PaymentLog.objects.filter(**self.ticketing.link).select_related("user")
        return {
            **super().get_context_data(**kwargs),
            "page": Paginator(entries, PAGE_SIZE).get_page(self.request.GET.get("page")),
        }
