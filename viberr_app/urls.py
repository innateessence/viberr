"""viberr URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/4.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.contrib import admin
from django.urls import include, path
from runner_control.build_output_api import download
from .health import health

urlpatterns = [
    path("", include("system_logs.urls")),
    path("health/", health, name="health"),
    path("admin/", admin.site.urls),
    path("", include("credentials.urls")),
    path("", include("projects.urls")),
    path("", include("work_queue.urls")),
    path("", include("runner_control.plan_urls")),
    path("api/v1/runner/", include("runner_control.urls")),
    path(
        "api/v1/operator/runs/<uuid:run_id>/build-outputs/<uuid:output_id>/",
        download,
        name="runner_build_output_download",
    ),
]
