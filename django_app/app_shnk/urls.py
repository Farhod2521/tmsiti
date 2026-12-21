
from django.urls import path
from . import analytics, certificates, shnq_views, support
from .views import KonstruktivKatalogListAPIView, MetodikQolanmaListAPIView, TexnikReglaamentListAPIView, StandardPdfToImagesAPIView, StandardListAPIView, QuizListAPIView, CustomerCreateAPIView, ShnkGroupWithInformationAPIView, ShnkDataImportAPIView

urlpatterns = [
    path("texnik-reglament/", TexnikReglaamentListAPIView.as_view(), name="texnik-reglament-list"),
    path("metodik/", MetodikQolanmaListAPIView.as_view(), name="metodik-list"),
    path("katalog/", KonstruktivKatalogListAPIView.as_view(), name="katalog-list"),
    path("standard-list/", StandardListAPIView.as_view()),
    path("standard/<slug:slug>/images/", StandardPdfToImagesAPIView.as_view()), 
    path("quiz/list/", QuizListAPIView.as_view()),
    path("customer/create/", CustomerCreateAPIView.as_view()),
    path('shnk-information/groups/', ShnkGroupWithInformationAPIView.as_view()),
    path('shnk-create/groups/', ShnkDataImportAPIView.as_view()),

    # SHNQ — lex.uz ko'rinishidagi matn va tahrirlar
    path("shnq/search/", shnq_views.ShnqSearchAPIView.as_view()),
    path("shnq/<int:pk>/", shnq_views.ShnqDocumentAPIView.as_view()),
    path("shnq/<int:pk>/download/", shnq_views.ShnqDownloadHitAPIView.as_view()),
    path("shnq/editions/<int:pk>/word/", shnq_views.EditionWordDownloadView.as_view()),
    path("shnq-admin/access/", shnq_views.ShnqAdminAccessAPIView.as_view()),
    path("shnq-admin/login/", shnq_views.ShnqAdminLoginAPIView.as_view()),
    path("shnq-admin/me/", shnq_views.ShnqAdminMeAPIView.as_view()),
    path("shnq-admin/documents/", shnq_views.ShnqAdminDocumentListAPIView.as_view()),
    path("shnq-admin/coverage/", shnq_views.ShnqAdminCoverageAPIView.as_view()),
    path("shnq-admin/documents/<int:pk>/", shnq_views.ShnqAdminDocumentDetailAPIView.as_view()),
    path("shnq-admin/documents/<int:pk>/editions/", shnq_views.ShnqAdminEditionCreateAPIView.as_view()),
    path("shnq-admin/editions/<int:pk>/", shnq_views.ShnqAdminEditionAPIView.as_view()),
    path("shnq-admin/editions/<int:pk>/reparse/", shnq_views.ShnqAdminEditionReparseAPIView.as_view()),
    path("shnq-admin/lex-sync/", shnq_views.LexSyncStatusAPIView.as_view()),
    path("shnq-admin/lex-sync/start/", shnq_views.LexSyncStartAPIView.as_view()),
    path("shnq-admin/lex-sync/stop/", shnq_views.LexSyncStopAPIView.as_view()),

    # Sayt yordamchisi: operator bilan chat va hujjatlarga takliflar
    path("chat/start/", support.ChatStartAPIView.as_view()),
    path("chat/<str:token>/messages/", support.ChatMessagesAPIView.as_view()),
    path("suggestions/", support.SuggestionCreateAPIView.as_view()),
    path("shnq-admin/chat/rooms/", support.AdminChatRoomsAPIView.as_view()),
    path("shnq-admin/chat/rooms/<int:pk>/messages/", support.AdminChatMessagesAPIView.as_view()),
    path("shnq-admin/badges/", support.AdminBadgesAPIView.as_view()),
    path("shnq-admin/certificates/", certificates.AdminCertificateListAPIView.as_view()),
    path("shnq-admin/certificates/import/", certificates.AdminCertificateImportAPIView.as_view()),
    # Ommaviy sertifikat API (sayt /certificate/<raqam> sahifasi ishlatadi)
    path("certificate/<str:number>/", certificates.PublicCertificateDetailAPIView.as_view()),
    path("certificate/<str:number>/png/", certificates.PublicCertificatePngAPIView.as_view()),
    path("certificate/<str:number>/pdf/", certificates.PublicCertificatePdfAPIView.as_view()),
    path("shnq-admin/suggestions/", support.AdminSuggestionListAPIView.as_view()),
    path("shnq-admin/suggestions/<int:pk>/", support.AdminSuggestionAPIView.as_view()),

    # Sayt statistikasi
    path("analytics/collect/", analytics.collect),
    path("shnq-admin/analytics/", analytics.AnalyticsReportAPIView.as_view()),

    # Qonunlar bo'limi (lex.uz dan avtomatik yuklangan)
    path("laws/", shnq_views.LawListAPIView.as_view()),
    path("laws/<int:pk>/", shnq_views.LawDocumentAPIView.as_view()),
    path("laws/editions/<int:pk>/word/", shnq_views.LawEditionWordDownloadView.as_view()),
]
