from django.contrib import admin
from django.urls import path

from cla_payment import views

app_name = "cla_payment"


def admin_path(route, view, name):
    """Page de l'admin : connexion et accès à l'admin obligatoires, puis droits vérifiés par TrackingView."""
    return path(f"<str:kind>/<int:pk>/{route}", admin.site.admin_view(view.as_view()), name=name)


urlpatterns = [
    admin_path("", views.DashboardView, "dashboard"),
    admin_path("import/", views.UploadView, "upload"),
    admin_path("import/<int:import_pk>/", views.PreviewView, "preview"),
    admin_path("billetterie/<int:source_pk>/retirer/", views.RemoveView, "remove"),
    admin_path("inscription/<int:registration_pk>/", views.RegistrationView, "registration"),
    admin_path("paiement/<int:payment_pk>/", views.PaymentView, "payment"),
    admin_path("mise-a-jour/", views.UpdateMarksView, "update_marks"),
    admin_path("historique/", views.HistoryView, "history"),
]
