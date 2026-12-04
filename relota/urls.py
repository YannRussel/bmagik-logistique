from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.templatetags.static import static
from django.urls import include, path
from django.views.generic import RedirectView

admin.site.site_header = "Bmagik — Administration"
admin.site.site_title = "Bmagik"
admin.site.index_title = "Paramètres"

urlpatterns = [
    path("admin/", admin.site.urls),
    # Certains navigateurs demandent /favicon.ico directement : on renvoie l'icône Bmagik
    path("favicon.ico", RedirectView.as_view(url=static("logistique/icones/favicon.png") + "?v=2", permanent=False)),
    path(
        "connexion/",
        auth_views.LoginView.as_view(template_name="logistique/login.html", redirect_authenticated_user=True),
        name="login",
    ),
    path("deconnexion/", auth_views.LogoutView.as_view(), name="logout"),
    path("", include("logistique.urls")),
    
]
