from django.urls import include, path

urlpatterns = [
    path("", include("payments.urls")),
    path("", include("invoicing.urls")),
]
