from django.urls import path
from django.views.generic import RedirectView
from . import account_views, norm_views, pwa_views, views

urlpatterns = [
    path('accounts/', account_views.account_view, name='account'),
    path('accounts/register/', account_views.register_view, name='register'),
    path('accounts/login/', account_views.login_view, name='login'),
    path('accounts/logout/', account_views.logout_view, name='logout'),
    path('accounts/delete/', account_views.delete_account_view, name='delete_account'),
    path('accounts/password-reset/', account_views.ResetRequestView.as_view(), name='password_reset'),
    path('accounts/password-reset/sent/', account_views.reset_sent_view, name='password_reset_sent'),
    path('accounts/reset/<uidb64>/<token>/', account_views.ResetConfirmView.as_view(), name='password_reset_confirm'),
    path('privacy/', account_views.privacy_view, name='privacy'),
    path('norm/', norm_views.norm_view, name='calorie_norm'),
    path('norm/save/', norm_views.norm_save_view, name='norm_save'),
    path('', views.planner_view, name='planner'),
    # Окремої сторінки «Ціль» більше нема: старі посилання ведуть на «Раціон» з тими самими параметрами
    path('goal/', RedirectView.as_view(pattern_name='planner', query_string=True)),
    path('goal/save/', views.goal_save_view, name='goal_save'),
    path('food/save/', views.food_save_view, name='food_save'),
    path('shopping/', views.shopping_view, name='shopping'),
    path('shopping/check/', views.shopping_check_view, name='shopping_check'),
    path('plans/', views.plan_list_view, name='plan_list'),
    path('plans/save/', views.plan_save_view, name='plan_save'),
    path('plans/<int:pk>/', views.plan_detail_view, name='plan_detail'),
    path('plans/<int:pk>/delete/', views.plan_delete_view, name='plan_delete'),
    path('silpo/login/', views.silpo_login_view, name='silpo_login'),
    path('silpo/callback/', views.silpo_callback_view, name='silpo_callback'),
    path('silpo/logout/', views.silpo_logout_view, name='silpo_logout'),
    path('silpo/prices/', views.silpo_prices_view, name='silpo_prices'),
    path('silpo/cart/', views.silpo_cart_view, name='silpo_cart'),
    # PWA: встановлення на телефон і робота без інтернету
    path('manifest.webmanifest', pwa_views.manifest_view, name='manifest'),
    path('sw.js', pwa_views.service_worker_view, name='service_worker'),
    path('offline/', pwa_views.offline_view, name='offline'),
]
