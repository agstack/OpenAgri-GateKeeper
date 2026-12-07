"""View helpers shared by the project's URL configuration."""

from django.shortcuts import redirect


def custom_page_not_found_view(request, exception):
    """404 handler: redirects every unknown page to the sign-in page."""
    return redirect('login')
