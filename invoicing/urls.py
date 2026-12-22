from django.contrib.auth import views as auth_views
from django.urls import path

from . import views

# Owner pages. Mounted under /majembe/ in billing/urls.py.
owner_urlpatterns = [
    path("login/", auth_views.LoginView.as_view(template_name="registration/login.html"), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("", views.dashboard, name="dashboard"),
    path("invoices/", views.invoice_list, name="invoice_list"),
    path("invoices/new/", views.invoice_create, name="invoice_create"),
    path("invoices/<int:pk>/", views.invoice_detail, name="invoice_detail"),
    path("invoices/<int:pk>/edit/", views.invoice_edit, name="invoice_edit"),
    path("invoices/<int:pk>/pdf/", views.invoice_pdf, name="invoice_pdf"),
    path("invoices/<int:pk>/issue/", views.invoice_issue, name="invoice_issue"),
    path("invoices/<int:pk>/record-paypal/", views.invoice_record_paypal, name="invoice_record_paypal"),
    path("clients/", views.client_list, name="client_list"),
    path("clients/new/", views.client_form, name="client_create"),
    path("clients/<int:pk>/edit/", views.client_form, name="client_edit"),
    path("receipts/", views.receipt_list, name="receipt_list"),
    path("receipts/<int:pk>/pdf/", views.receipt_pdf, name="receipt_pdf"),
    path("settings/", views.business_settings, name="business_settings"),
]

# Public, token-protected pages (no login). These stay at the root so payment links keep working.
public_urlpatterns = [
    path("i/<str:token>/", views.public_invoice, name="public_invoice"),
    path("i/<str:token>/invoice.pdf", views.public_invoice_pdf, name="public_invoice_pdf"),
    path("i/<str:token>/receipts/<int:pk>.pdf", views.public_receipt_pdf, name="public_receipt_pdf"),
    # Older email links point here: the most recent receipt.
    path("i/<str:token>/receipt.pdf", views.public_receipt_pdf, name="public_receipt_latest"),
]

urlpatterns = owner_urlpatterns + public_urlpatterns
