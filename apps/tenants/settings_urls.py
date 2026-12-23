from django.urls import path

from apps.crm.views import config as crm

from . import settings_views as views

app_name = 'settings'

urlpatterns = [
    path('', views.SettingsHomeView.as_view(), name='home'),
    path('company/', views.CompanyProfileView.as_view(), name='company'),
    path('security/', views.SectionView.as_view(section_key='security'), name='security'),
    path('notifications/', views.SectionView.as_view(section_key='notifications'), name='notifications'),
    path('crm/', views.SectionView.as_view(section_key='crm'), name='crm'),
    path('crm/units/', crm.UnitList.as_view(), name='crm_units'),
    path('crm/units/<int:pk>/', crm.UnitDetail.as_view(), name='crm_unit'),
    path('crm/lists/', crm.Lists.as_view(), name='crm_lists'),
    path('integrations/', crm.Integrations.as_view(), name='integrations'),
    path('notifications/test-email/', views.TestEmailView.as_view(), name='test_email'),
    path('jobs/', views.JobsView.as_view(), name='jobs'),
    path('personal/', views.PersonalPreferencesView.as_view(), name='personal'),
]
