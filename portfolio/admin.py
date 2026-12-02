from django.contrib import admin
from .models import (
    AnalysisPost,
    AnalysisRun,
    Dataset,
    ModelArtifact,
    PeerChallenge,
    Post,
    ProcessedProPayment,
    ProSubscription,
)


@admin.register(AnalysisPost)
class AnalysisPostAdmin(admin.ModelAdmin):
    list_display = (
        'title',
        'domain',
        'author',
        'version',
        'is_pro',
        'created_at',
    )
    list_filter = ('domain', 'is_pro', 'created_at')
    search_fields = ('title', 'key_claim', 'author__username', 'slug')
    prepopulated_fields = {'slug': ('title',)}
    filter_horizontal = ('datasets',)


@admin.register(Dataset)
class DatasetAdmin(admin.ModelAdmin):
    list_display = (
        'name',
        'uploader',
        'row_count',
        'column_count',
        'is_pro_only',
        'created_at',
    )
    list_filter = ('is_pro_only', 'created_at')
    search_fields = ('name', 'slug', 'description', 'uploader__username')
    prepopulated_fields = {'slug': ('name',)}


@admin.register(PeerChallenge)
class PeerChallengeAdmin(admin.ModelAdmin):
    list_display = (
        'post',
        'challenger',
        'category',
        'resolved_in_version',
        'created_at',
    )
    list_filter = ('category', 'created_at')
    search_fields = ('post__title', 'challenger__username', 'critique')


@admin.register(ProSubscription)
class ProSubscriptionAdmin(admin.ModelAdmin):
    list_display = ('user', 'is_active', 'provider', 'reference', 'expires_at')
    list_filter = ('is_active', 'provider', 'expires_at')
    search_fields = ('user__username', 'user__email', 'reference')


@admin.register(ProcessedProPayment)
class ProcessedProPaymentAdmin(admin.ModelAdmin):
    list_display = ('provider', 'transaction_reference', 'subscription', 'processed_at')
    list_filter = ('provider', 'processed_at')
    search_fields = ('transaction_reference', 'subscription__user__username')


admin.site.register(Post)


@admin.register(AnalysisRun)
class AnalysisRunAdmin(admin.ModelAdmin):
    list_display = (
        'title',
        'owner',
        'status',
        'problem_type',
        'target_column',
        'created_at',
        'updated_at',
    )
    list_filter = ('status', 'problem_type', 'created_at')
    search_fields = ('title', 'owner__username', 'target_column', 'error_message')
    readonly_fields = ('created_at', 'updated_at')


@admin.register(ModelArtifact)
class ModelArtifactAdmin(admin.ModelAdmin):
    list_display = (
        'name',
        'version',
        'model_type',
        'post',
        'updated_at',
    )
    list_filter = ('model_type', 'updated_at')
    search_fields = ('name', 'post__title', 'model_type', 'artifact_path')

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser