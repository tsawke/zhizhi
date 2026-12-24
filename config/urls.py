from django.urls import include, path

urlpatterns = [path("", include("ledger.urls"))]
handler403 = "ledger.pages.forbidden"
handler404 = "ledger.pages.page_not_found"
