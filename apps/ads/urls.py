"""URLs for the ads pages."""

from django.urls import path

from . import views

app_name = "ads"

urlpatterns = [
    path("", views.overview, name="overview"),
    path("plans/", views.plan_list, name="plan_list"),
    path("plans/import/", views.plan_import_view, name="plan_import"),
    path("plan-views/", views.plan_views, name="plan_views"),
    path("plan-views/<uuid:view_id>/", views.plan_view, name="plan_view"),
    path("plans/<uuid:plan_id>/", views.plan_detail, name="plan_detail"),
    path("plans/<uuid:plan_id>/chart/", views.plan_chart, name="plan_chart"),
    path("plans/<uuid:plan_id>/update/", views.plan_update, name="plan_update"),
    path("plans/<uuid:plan_id>/phases/", views.plan_phases, name="plan_phases"),
    path("plans/<uuid:plan_id>/phases/<uuid:phase_id>/", views.plan_phase, name="plan_phase"),
    path("plans/<uuid:plan_id>/rows/", views.plan_rows, name="plan_rows"),
    path("plans/<uuid:plan_id>/rows/reorder/", views.plan_rows_reorder, name="plan_rows_reorder"),
    path("plans/<uuid:plan_id>/rows/paste/", views.plan_rows_paste, name="plan_rows_paste"),
    path("plans/<uuid:plan_id>/rows/section/", views.plan_rows_section, name="plan_rows_section"),
    path("plans/<uuid:plan_id>/rows/<uuid:row_id>/", views.plan_row, name="plan_row"),
]
