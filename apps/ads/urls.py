"""URLs for the ads pages."""

from django.urls import path

from . import views

app_name = "ads"

urlpatterns = [
    path("", views.overview, name="overview"),
]
