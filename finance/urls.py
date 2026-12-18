from django.urls import path
from . import views
app_name = 'expenses'
urlpatterns = [
    path('',                            views.transaction_list,   name='list'),
    path('add/',                        views.add_transaction,    name='add'),
    path('<int:pk>/edit/',              views.edit_transaction,   name='edit'),
    path('<int:pk>/delete/',            views.delete_transaction, name='delete'),
    path('entry/<int:pk>/update/',      views.update_expense_entry, name='entry_update'),
    path('day/save/',                   views.save_expense_day,   name='save_day'),
    path('bulk-delete-by-sites/',       views.delete_expenses_by_sites, name='delete_expenses_by_sites'),
    path('debug-site-match/',           views.debug_site_match, name='debug_site_match'),
    path('export/pdf/',                 views.export_expenses_pdf,   name='export_pdf'),
    path('export/excel/',               views.export_expenses_excel, name='export_excel'),
    # Per-site card downloads — the "Download" button on every card.
    # site_key is the card's key; '' is the "Other entries" bucket.
    path('card/<str:site_key>/pdf/',   views.export_card_pdf,   name='card_export_pdf'),
    path('card/<str:site_key>/excel/', views.export_card_excel, name='card_export_excel'),
    path('card/_other/pdf/',           views.export_card_pdf,   {'site_key': ''}, name='card_export_pdf_other'),
    path('card/_other/excel/',         views.export_card_excel, {'site_key': ''}, name='card_export_excel_other'),
    path('categories/',                 views.category_list,      name='categories'),
    path('categories/<int:pk>/delete/', views.delete_category,    name='delete_category'),

    # Compat aliases referenced by transactions/list.html AJAX flow
    path('add/',                        views.add_transaction,    name='save_ajax'),
]
