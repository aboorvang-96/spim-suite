from django.urls import path
from . import views

app_name = 'attendance'

urlpatterns = [
    path('', views.index, name='index'),
    path('load/', views.load_attendance, name='load_attendance'),
    path('save/', views.save_attendance, name='save_attendance'),
    path('cycle-summary/', views.cycle_summary, name='cycle_summary'),
    path('delete/', views.delete_attendance, name='delete_attendance'),
    path('remarks/unlock/', views.unlock_remarks, name='unlock_remarks'),
    path('machines/suggest/', views.machine_suggest, name='machine_suggest'),
    path('client-sites/suggest/', views.client_site_suggest, name='client_site_suggest'),
    path('salary/', views.salary_tab, name='salary_tab'),
    path('register-salary/', views.register_salary, name='register_salary'),
]
