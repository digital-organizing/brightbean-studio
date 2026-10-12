from allauth.account.forms import SignupForm as AllauthSignupForm
from allauth.core import context
from django import forms

from .signup_links import signup_allowed_for


class SignupForm(AllauthSignupForm):
    """Signup that honors ``SIGNUP_ALLOWED_EMAIL_DOMAINS``."""

    def clean_email(self):
        email = super().clean_email()
        if not signup_allowed_for(context.request, email):
            raise forms.ValidationError("Sign up is not open for this email address. Ask for an invitation instead.")
        return email
