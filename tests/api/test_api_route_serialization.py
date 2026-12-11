import inspect

import pytest
from fastapi import Response
from fastapi.datastructures import DefaultPlaceholder
from fastapi.routing import APIRoute

from api import main, scenario_runner, eco_ci, power_hog, carbondb, software

# Routes are collected from the routers directly, as api.main only includes the routers that are activated in the config
ROUTES = [route for route in main.app.routes if isinstance(route, APIRoute) and route.endpoint.__module__ == 'api.main']
for module in (scenario_runner, eco_ci, power_hog, carbondb, software):
    ROUTES.extend(route for route in module.router.routes if isinstance(route, APIRoute))

def _route_id(route):
    return f"{route.endpoint.__module__}.{route.endpoint.__name__} ({','.join(sorted(route.methods))} {route.path})"

# Safeguard: FastAPI only serializes a returned dict directly to JSON bytes via pydantic's Rust core if the route has a
# return annotation (or response_model) and no custom response_class. Without one it silently falls back to
# jsonable_encoder + json.dumps, which is >10x slower on big payloads (e.g. /v1/measurements/single) and
# serializes datetime objects differently.
# Routes that only ever return Response objects (204, badges, 410 JSONResponse etc.) must be annotated with -> Response
@pytest.mark.parametrize('route', ROUTES, ids=_route_id)
def test_route_uses_fast_json_serialization(route):
    return_annotation = inspect.signature(route.endpoint).return_annotation

    assert return_annotation is not inspect.Signature.empty, \
        'Route has no return annotation. Use -> dict[str, Any] for routes returning a dict or -> Response for routes only returning Response objects'

    if inspect.isclass(return_annotation) and issubclass(return_annotation, Response):
        return

    assert route.response_field is not None, 'Route returns a dict but FastAPI did not create a response field from the annotation'
    assert isinstance(route.response_class, DefaultPlaceholder), 'A custom response_class disables FastAPI\'s direct JSON serialization'

def test_routes_collected():
    assert len(ROUTES) > 50
