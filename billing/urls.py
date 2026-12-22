from django.urls import include, path

from invoicing import views as error_views
from invoicing.urls import owner_urlpatterns, public_urlpatterns

urlpatterns = [
    path("", include("payments.urls")),
    path("", include(public_urlpatterns)),
    # The owner's app lives under a private prefix. The main domain has no pages, so it returns 404.
    path("majembe/", include(owner_urlpatterns)),
]

handler403 = error_views.permission_denied
handler404 = error_views.page_not_found
handler500 = error_views.server_error
