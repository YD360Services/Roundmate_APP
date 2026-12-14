"""Rules-based model routing (plain Python, no LLM picks the LLM). See docs/Intelligence_Routing_LLD.md (workspace docs)."""
from app.routing import decision_log
from app.routing import features as tasks
from app.routing.features import RouteContext, RouteFeatures, task_from_prompt
from app.routing.quality import quality_store
from app.routing.router import ModelChain, RoutePlan, route
from app.routing.stats import route_stats

__all__ = ["decision_log", "tasks", "quality_store", "RouteContext", "RouteFeatures", "RoutePlan", "ModelChain", "route", "route_stats", "task_from_prompt"]
