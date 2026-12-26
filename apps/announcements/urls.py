from django.urls import path

from . import views

app_name = 'announcements'

urlpatterns = [
    path('', views.board, name='board'),
    path('add/', views.write, name='add'),
    path('unread/', views.unread, name='unread'),
    path('<int:pk>/', views.detail, name='detail'),
    path('<int:pk>/edit/', views.write, name='edit'),
    path('<int:pk>/delete/', views.delete, name='delete'),
    path('<int:pk>/read/', views.read, name='read'),
    path('<int:pk>/remind/', views.remind, name='remind'),
    path('<int:pk>/attachment/', views.attachment, name='attachment'),
]
