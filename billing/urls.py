from django.urls import include, path

from invoicing import views as error_views

urlpatterns = [
    path("", include("payments.urls")),
    path("", include("invoicing.urls")),
]

handler403 = error_views.permission_denied
handler404 = error_views.page_not_found
handler500 = error_views.server_error
