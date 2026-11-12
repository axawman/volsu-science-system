from django.urls import path

from .views import gost_check, guide_file_download, guide_index, guide_section

urlpatterns = [
    path("", guide_index, name="guide_index"),
    # Должен стоять выше "<slug:slug>/", иначе адрес перехватит страница раздела
    path("check/", gost_check, name="gost_check"),
    path("files/<int:file_id>/", guide_file_download, name="guide_file_download"),
    path("<slug:slug>/", guide_section, name="guide_section"),
]
