from django.urls import path

from . import settings_views as views

app_name = 'settings'

urlpatterns = [
    path('', views.SettingsHomeView.as_view(), name='home'),
    path('company/', views.CompanyProfileView.as_view(), name='company'),
    path('security/', views.SectionView.as_view(section_key='security'), name='security'),
    path('notifications/', views.SectionView.as_view(section_key='notifications'), name='notifications'),
    path('notifications/test-email/', views.TestEmailView.as_view(), name='test_email'),
    path('personal/', views.PersonalPreferencesView.as_view(), name='personal'),
]
