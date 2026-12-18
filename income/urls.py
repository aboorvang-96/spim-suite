from django.urls import path
from . import views

app_name = 'income'

urlpatterns = [
    path('', views.income_list, name='list'),
    path('add/', views.income_add, name='add'),
    path('export/csv/', views.income_export_csv, name='export_csv'),
    # Per-site Income card downloads
    path('card/<str:site_key>/pdf/',   views.export_income_card_pdf,   name='card_export_pdf'),
    path('card/<str:site_key>/excel/', views.export_income_card_excel, name='card_export_excel'),
    path('card/_other/pdf/',           views.export_income_card_pdf,   {'site_key': ''}, name='card_export_pdf_other'),
    path('card/_other/excel/',         views.export_income_card_excel, {'site_key': ''}, name='card_export_excel_other'),
    path('<int:pk>/edit/', views.income_edit, name='edit'),
    path('<int:pk>/delete/', views.income_delete, name='delete'),
    path('entry/<int:pk>/update/', views.update_income_entry, name='entry_update'),
    path('bulk-delete-by-sites/', views.delete_incomes_by_sites, name='delete_incomes_by_sites'),
    path('debug-site-match/',     views.debug_site_match_income, name='debug_site_match'),
    path('api/sources/', views.shared_sources_api, name='sources_api'),
    path('api/accounts/', views.shared_accounts_api, name='accounts_api'),
    path('api/autocomplete/', views.income_autocomplete_api, name='autocomplete'),
]
