from django.urls import path
<<<<<<< HEAD

=======
>>>>>>> f891b33 (stk-push)
from . import views

urlpatterns = [
    path('',views.payment_view,name='payment'),
<<<<<<< HEAD
    path("stk-push/", views.stk_push_view, name="stk_push"),
    path("callback/", views.payment_callback, name="payment_callback"),
    path("stk-status/", views.stk_status_view, name="stk_status"),
    path("status/<str:checkout_id>/", views.payment_status, name="payment_status"),
=======
    path('callback/', views.payment_callback, name='callback'),
    path('stk-status/', views.stk_status_view, name='stk_status'),
>>>>>>> f891b33 (stk-push)
]