# aegis/forms.py

from django import forms
from django.contrib.auth import password_validation
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from .models import DefaultAuthUserExtend


class UserRegistrationForm(forms.ModelForm):
    first_name = forms.CharField(
        widget=forms.TextInput(attrs={
            "class": "form-floating form-floating-custom mb-3 textinput form-control",
            "placeholder": "First Name (Optional)"
        }),
        label="",
        max_length=150,
        required=False,
    )

    last_name = forms.CharField(
        widget=forms.TextInput(attrs={
            "class": "form-floating form-floating-custom mb-3 textinput form-control",
            "placeholder": "Last Name (Optional)"
        }),
        label="",
        max_length=150,
        required=False,
    )

    username = forms.CharField(
        widget=forms.TextInput(attrs={
            "class": "form-floating form-floating-custom mb-3 textinput form-control",
            "placeholder": "Username (Required)"
        }),
        label="",
        help_text="",
        max_length=150,
        validators=[UnicodeUsernameValidator()],
        error_messages={
            "unique": _("A user with that username already exists."),
        },
    )

    email = forms.EmailField(
        widget=forms.EmailInput(attrs={
            "class": "form-floating form-floating-custom mb-3 emailinput form-control",
            "placeholder": "Email (Required)"
        }),
        label="",
    )

    password = forms.CharField(
        widget=forms.PasswordInput(attrs={
            "class": "form-floating form-floating-custom mb-3 passwordinput form-control",
            "placeholder": "Password (Required)"
        }),
        label="",
        help_text="",
    )

    password_confirm = forms.CharField(
        widget=forms.PasswordInput(attrs={
            "class": "form-floating form-floating-custom mb-3 passwordinput form-control",
            "placeholder": "Confirm Password (Required)"
        }),
        label="",
        help_text="",
    )

    # service_name = forms.ChoiceField(
    #     widget=forms.Select(attrs={
    #         "class": "form-floating form-floating-custom mb-3 select form-control",
    #     }),
    #     choices=[('', 'Please select service type (Required)')] + DefaultAuthUserExtend.SERVICE_NAME_CHOICES,
    #     label="",
    #     required=True,
    # )

    class Meta:
        model = DefaultAuthUserExtend
        fields = ["first_name", "last_name", "username", "email", "password", "password_confirm"]

    # Sign-in accepts a username or an email, so neither may equal an existing username or email
    # (in any letter case), or one person could stop another from signing in. The messages are the
    # usual "already exists" ones and say nothing about which kind of account matched.
    def clean_username(self):
        username = self.cleaned_data.get("username") or ""
        if DefaultAuthUserExtend.objects.filter(
            Q(username__iexact=username) | Q(email__iexact=username)
        ).exists():
            raise forms.ValidationError(self.fields["username"].error_messages["unique"], code="unique")
        return username

    def clean_email(self):
        email = (self.cleaned_data.get("email") or "").strip().lower()
        if DefaultAuthUserExtend.objects.filter(Q(email__iexact=email) | Q(username__iexact=email)).exists():
            raise forms.ValidationError("This email is already registered.")
        return email

    def clean(self):
        cleaned_data = super().clean()
        password = cleaned_data.get("password")
        password_confirm = cleaned_data.get("password_confirm")
        if password:
            # The checks in AUTH_PASSWORD_VALIDATORS (settings.py), including "not too similar to the
            # username, name or email", against an unsaved user holding what was typed.
            candidate = DefaultAuthUserExtend(
                username=cleaned_data.get("username") or "",
                email=cleaned_data.get("email") or "",
                first_name=cleaned_data.get("first_name") or "",
                last_name=cleaned_data.get("last_name") or "",
            )
            try:
                password_validation.validate_password(password, user=candidate)
            except ValidationError as exc:
                self.add_error("password", exc)
        if password and password_confirm and password != password_confirm:
            self.add_error("password_confirm", "Passwords do not match.")
        return cleaned_data


class UserLoginForm(forms.Form):
    username = forms.CharField(
        widget=forms.TextInput(attrs={
            "class": "form-floating form-floating-custom mb-3 textinput form-control",
            "placeholder": "Username or Email (Required)"
        }),
        label="",
        help_text="",
        max_length=150,
    )

    password = forms.CharField(
        widget=forms.PasswordInput(attrs={
            "class": "form-floating form-floating-custom mb-3 passwordinput form-control",
            "placeholder": "Password (Required)"
        }),
        label=""
    )

    # service_name = forms.ChoiceField(
    #     widget=forms.Select(attrs={
    #         "class": "form-floating form-floating-custom mb-3 select form-control",
    #     }),
    #     choices=[('', 'Please select service type (Required)')] + DefaultAuthUserExtend.SERVICE_NAME_CHOICES,
    #     label="",
    #     required=True,
    # )
