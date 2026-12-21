from django.urls import path

from . import views

urlpatterns = [
    path("i/<str:token>/mpesa/", views.mpesa_start, name="mpesa_start"),
    path("i/<str:token>/paypal/", views.paypal_start, name="paypal_start"),
    path("i/<str:token>/paypal/return/", views.paypal_return, name="paypal_return"),
    path("i/<str:token>/paypal/cancel/", views.paypal_cancel, name="paypal_cancel"),
    path("i/<str:token>/status/<int:attempt_id>/", views.attempt_status, name="attempt_status"),
    path("payments/payhero/callback/", views.payhero_callback, name="payhero_callback"),
    path("payments/paypal/webhook/", views.paypal_webhook, name="paypal_webhook"),
]
