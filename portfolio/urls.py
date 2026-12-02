from django.urls import path
from .views import (
    PostDetailView, 
    PostCreateView, 
    PostUpdateView, 
    PostDeleteView,
    UserPostListView
)
from . import views

urlpatterns = [
    path('', views.AnalysisFeedView.as_view(), name='portfolio-home'),
    path('analysis/start/', views.analysis_start, name='analysis-start'),
    path(
        'statistical-analysis/',
        views.statistical_analysis,
        name='statistical-analysis',
    ),
    path('stories/', views.StoryListView.as_view(), name='story-feed'),
    path('analysis/<slug:slug>/', views.AnalysisDetailView.as_view(), name='analysis-detail'),
    path(
        'analysis/<slug:slug>/challenge/',
        views.create_peer_challenge,
        name='peer-challenge-create',
    ),
    path(
        'analysis/<slug:slug>/models/<int:artifact_id>/score/',
        views.score_analysis_model,
        name='analysis-model-score',
    ),
    path(
        'analysis/<slug:slug>/toolkit/',
        views.analysis_toolkit,
        name='analysis-toolkit',
    ),
    path('toolkits/', views.pro_toolkits, name='pro-toolkits'),
    path('datasets/', views.DatasetListView.as_view(), name='dataset-list'),
    path('datasets/upload/', views.dataset_upload, name='dataset-upload'),
    path(
        'datasets/<slug:slug>/delete/',
        views.DatasetDeleteView.as_view(),
        name='dataset-delete',
    ),
    path('datasets/<slug:slug>/', views.dataset_detail, name='dataset-detail'),
    path('pipeline/', views.PipelineRunHistoryView.as_view(), name='pipeline-history'),
    path('pipeline/new/', views.pipeline_upload, name='pipeline-upload'),
    path(
        'pipeline/<int:pk>/delete/',
        views.PipelineRunDeleteView.as_view(),
        name='pipeline-delete',
    ),
    path(
        'pipeline/<int:pk>/',
        views.PipelineRunDetailView.as_view(),
        name='pipeline-detail',
    ),
    path(
        'pipeline/<int:pk>/report.md',
        views.download_pipeline_report_markdown,
        name='pipeline-report-md',
    ),
    path(
        'pipeline/<int:pk>/report.html',
        views.download_pipeline_report_html,
        name='pipeline-report-html',
    ),
    path(
        'pipeline/<int:pk>/cleaned.csv',
        views.download_pipeline_cleaned_csv,
        name='pipeline-cleaned-csv',
    ),
    path(
        'pipeline/<int:pk>/manifest.json',
        views.download_analysis_manifest,
        name='analysis-manifest',
    ),
    path(
        'pipeline/<int:pk>/status.json',
        views.pipeline_run_status,
        name='pipeline-status',
    ),
    path('pro/checkout/', views.pro_checkout, name='pro-checkout'),
    path(
        'payments/<str:provider>/webhook/',
        views.pro_payment_webhook,
        name='pro-payment-webhook',
    ),
    path('user/<str:username>', UserPostListView.as_view(), name='user-posts'),
    path('post/<int:pk>/', PostDetailView.as_view(), name='post-detail'),
    path(
        'post/<int:pk>/comments/',
        views.create_comment,
        name='post-comment-create',
    ),
    path(
        'post/<int:pk>/comments/preview/',
        views.comment_preview,
        name='post-comments-preview',
    ),
    path('post/new/', PostCreateView.as_view(), name='post-create'),
    path('post/<int:pk>/update/', PostUpdateView.as_view(), name='post-update'),
    path('post/<int:pk>/delete/', PostDeleteView.as_view(), name='post-delete'),
    path('about/', views.about, name='portfolio-about'),
]



# <app>/<model>_<viewtype>.html