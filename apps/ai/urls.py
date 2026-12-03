from django.urls import path
from apps.ai.views import (
    AIAnomaliesView,
    AIEnergyAnalyticsView,
    AIFinancialSavingsView,
    AIRecommendationsView,
    AIReportPDFView,
    AITelemetryIntelligenceView,
)

app_name = 'ai'

urlpatterns = [
    path('energy-analytics/', AIEnergyAnalyticsView.as_view(), name='ai-energy-analytics'),
    path('telemetry-intelligence/', AITelemetryIntelligenceView.as_view(), name='ai-telemetry-intelligence'),
    path('anomalies/', AIAnomaliesView.as_view(), name='ai-anomalies'),
    path('recommendations/', AIRecommendationsView.as_view(), name='ai-recommendations'),
    path('financial-savings/', AIFinancialSavingsView.as_view(), name='ai-financial-savings'),
    path('reports/pdf/', AIReportPDFView.as_view(), name='ai-report-pdf'),
]
