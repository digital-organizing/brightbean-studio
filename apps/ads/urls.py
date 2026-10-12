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
    path("plans/<uuid:plan_id>/rows/<uuid:row_id>/creatives/", views.plan_row_creatives, name="plan_row_creatives"),
    path("plans/<uuid:plan_id>/rows/<uuid:row_id>/push/", views.plan_row_push, name="plan_row_push"),
    path("plans/<uuid:plan_id>/rows/<uuid:row_id>/pull/", views.plan_row_pull, name="plan_row_pull"),
    path("meta/pages/", views.meta_pages, name="meta_pages"),
    path("meta/connect/", views.meta_connect, name="meta_connect"),
    path("meta/disconnect/", views.meta_disconnect, name="meta_disconnect"),
    path("creatives/", views.creative_list, name="creative_list"),
    path("creatives/<uuid:creative_id>/", views.creative_detail, name="creative_detail"),
    path(
        "creatives/<uuid:creative_id>/versions/<uuid:version_id>/assets/",
        views.creative_assets,
        name="creative_assets",
    ),
    path(
        "creatives/<uuid:creative_id>/versions/<uuid:version_id>/assets/<uuid:asset_id>/delete/",
        views.creative_asset_delete,
        name="creative_asset_delete",
    ),
    path(
        "creatives/<uuid:creative_id>/versions/<uuid:version_id>/library/",
        views.creative_library,
        name="creative_library",
    ),
]
