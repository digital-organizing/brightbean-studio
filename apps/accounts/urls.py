from django.conf import settings
from django.urls import path
from django.views.generic import RedirectView

from . import views
from .views_signup import InvitePrefillSignupView, SignupLinkLoginView

app_name = "accounts"

# With Google alone, the login page is also where an account is created.
signup = (
    RedirectView.as_view(pattern_name="account_login", query_string=True)
    if settings.GOOGLE_LOGIN_ONLY
    else InvitePrefillSignupView.as_view()
)

urlpatterns = [
    path("login/", SignupLinkLoginView.as_view(), name="account_login"),
    path("signup/", signup, name="account_signup"),
    path("accept-terms/", views.accept_terms, name="accept_terms"),
    path("settings/", views.account_settings, name="settings"),
    path("logout/", views.logout_view, name="logout"),
    path("review-banner/dismiss/", views.dismiss_review_banner, name="dismiss_review_banner"),
]
