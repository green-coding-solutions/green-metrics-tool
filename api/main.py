# It seems like FastAPI already enables faulthandler as it shows stacktrace on SEGFAULT
# Is the redundant call problematic?
import sys
import faulthandler
faulthandler.enable(file=sys.__stderr__)  # will catch segfaults and write to stderr
from datetime import date
from typing import Any, Literal

from fastapi import FastAPI, Request, Response, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from starlette.responses import RedirectResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.datastructures import Headers as StarletteHeaders

from api.api_helpers import authenticate, MAX_LOG_CHARS

from lib.global_config import GlobalConfig
from lib import error_helpers
from lib.user import User
from lib.db import DB
from lib.secure_variable import SecureVariable

from api.object_specifications import UserSetting, SystemLogDelete, ClusterService

app = FastAPI()

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    # Client-caused (often crawlers following route templates) => warning, not error
    error_helpers.log_warning(
        'Error in API call - validation_exception_handler',
        log_label='422',
        url=request.url,
        query_params=request.query_params,
        client=request.client,
        headers=obfuscate_authentication_token(request.headers),
        body=exc.body,
        details=exc.errors(),
        exception=exc,
        previous_exception=exc.__context__
    )
    return JSONResponse(
        status_code=422, # HTTP_422_UNPROCESSABLE_ENTITY
        content=jsonable_encoder({'success': False, 'err': exc.errors(), 'body': exc.body}),
    )

@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request, exc):
    body = await request.body()
    # 4xx are client-caused (crawlers, wrong methods, missing auth) and only relevant as a trend => warning
    log_function = error_helpers.log_warning if exc.status_code < 500 else error_helpers.log_error
    log_function(
        'Error in API call - http_exception_handler',
        log_label=str(exc.status_code),
        url=request.url,
        query_params=request.query_params,
        client=request.client,
        headers=obfuscate_authentication_token(request.headers),
        body=body,
        details=exc.detail,
        exception=exc,
        previous_exception=exc.__context__
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=jsonable_encoder({'success': False, 'err': exc.detail}),
    )

async def catch_exceptions_middleware(request: Request, call_next):
    #pylint: disable=broad-except
    body = None

    try:
        body = await request.body()
        return await call_next(request)
    except Exception as exc:
        error_helpers.log_error(
            'Error in API call - catch_exceptions_middleware',
            log_label='500',
            url=request.url,
            query_params=request.query_params,
            client=request.client,
            headers=obfuscate_authentication_token(request.headers),
            body=body,
            exception=exc,
            previous_exception=exc.__context__
        )
        return JSONResponse(
            content={
                'success': False,
                'err': 'Technical error with getting data from the API - Please contact us: info@green-coding.io',
            },
            status_code=500,
        )

# Binding the Exception middleware must confusingly come BEFORE the CORS middleware.
# Otherwise CORS will not be sent in response
app.middleware('http')(catch_exceptions_middleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=GlobalConfig().config['cluster']['cors_allowed_origins'],
    allow_credentials=True,
    allow_methods=['*'],
    allow_headers=['*'],
)

def obfuscate_authentication_token(headers: StarletteHeaders):
    headers_mut = headers.mutablecopy()
    if 'x-authentication' in headers_mut:
        try:
            authentication_token = headers_mut['x-authentication']
            if not authentication_token or authentication_token.strip() == '': # Note that if no token is supplied this will authenticate as the DEFAULT user, which in FOSS systems has full capabilities
                authentication_token = 'DEFAULT'

            user = User.authenticate(SecureVariable(authentication_token))
            headers_mut['x-authentication'] = f"****TOKEN REMOVED FOR USER {user._name} ({user._id})****"
        except Exception as exc: # pylint: disable=broad-exception-caught
            error_helpers.log_error(
                'Could not resolve user name for authentication token',
                headers=headers,
                token=headers['x-authentication'],
                exception=exc,
                previous_exception=exc.__context__
            )

    return headers_mut

#############################################################
##### Unauthorized routes. These can be used by any user ####
#############################################################

# Self documentation from FastAPI
@app.get('/')
async def home() -> Response:
    return RedirectResponse(url='/docs')

@app.get('/robots.txt')
async def robots_txt() -> Response:
    data =  "User-agent: *\n"
    data += "Disallow: /"
    return Response(content=data, media_type='text/plain')


#####################################################################################################################
##### Authorized routes.                                                                                         ####
##### These routes respect the authentication token and will restrict to visible users (GET) or insert user_id (POST) ####
#####################################################################################################################

# @app.get('/v1/authentication/new')
# This will fail if the DB insert fails but still report 'success': True
# Must be reworked if we want to allow API based token generation
# async def get_authentication_token(name: str = None):
#     if name is not None and name.strip() == '':
#         name = None
#     return {'success': True, 'data': User.get_new(name)}

# Read your own authentication token. Used by AJAX requests to test if token is valid and save it in local storage
@app.get('/v1/user/settings')
async def get_user_settings(user: User = Depends(authenticate)) -> dict[str, Any]:
    return {'success': True, 'data': user.to_dict()}

@app.put('/v1/user/setting')
async def update_user_setting(setting: UserSetting, user: User = Depends(authenticate)) -> Response:

    try:
        user.change_setting(setting.name, setting.value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return Response(status_code=202) # No-Content

@app.get('/v1/cluster/status')
async def get_cluster_status(
    machine_id: int | None = None,
    service: ClusterService | None = None,
    # Endpoint without user restriction on DB. But authenticate() must be present to check if route is allowed in general
    user: User = Depends(authenticate) # pylint: disable=unused-argument
    ) -> dict[str, Any]:

    params = []
    machine_id_condition = ''
    service_condition = ''

    # if no machine / service is listed in the entry it means it affects ALL machines / services. Thus we include NULL
    if machine_id is not None:
        machine_id_condition = 'AND (machine_id = %s OR machine_id IS NULL)'
        params.append(machine_id)

    if service is not None:
        service_condition = 'AND (service = %s OR service IS NULL)'
        params.append(service.value)

    query = f'''
        SELECT id, message, resolved, created_at, machine_id, service
        FROM cluster_status_messages
        WHERE
            resolved = false
            {machine_id_condition}
            {service_condition}
        ORDER BY created_at ASC
    '''

    data = DB().fetch_all(query, params=params)

    if data is None or data == []:
        return Response(status_code=204)  # No-Content

    return {'success': True, 'data': data}


@app.get('/v1/cluster/status/history')
async def get_cluster_status_history(
    # Endpoint without user restriction on DB. But authenticate() must be present to check if route is allowed in general
    user: User = Depends(authenticate) # pylint: disable=unused-argument
    ) -> dict[str, Any]:
    query = '''
        SELECT id, message, resolved, created_at
        FROM cluster_status_messages
        ORDER BY created_at DESC
    '''

    data = DB().fetch_all(query)

    if data is None or data == []:
        return Response(status_code=204)  # No-Content

    return {'success': True, 'data': data}

@app.get('/v1/cluster/changelog')
async def get_cluster_changelog(
    machine_id: int | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    show_package_updates: bool | None = None,
    # Endpoint without user restriction on DB. But authenticate() must be present to check if route is allowed in general
    user: User = Depends(authenticate) # pylint: disable=unused-argument
    ) -> dict[str, Any]:

    params = []
    machine_id_condition = ''
    start_date_condition = ''
    end_date_condition = ''
    package_updates_condition = ''

    # if no machine is listed in the entry it means it is valid for ALL machines. Thus we include NULL
    if machine_id is not None:
        machine_id_condition = 'AND (machine_id = %s OR machine_id IS NULL)'
        params.append(machine_id)

    if start_date is not None:
        start_date_condition = 'AND created_at >= %s'
        params.append(start_date)

    if end_date is not None:
        end_date_condition = 'AND DATE(created_at) <= %s'
        params.append(end_date)

    if show_package_updates is False:
        package_updates_condition = " AND message NOT LIKE '{\"[%%' "

    query = f"""
        SELECT id, message, machine_id, created_at
        FROM cluster_changelog
        WHERE
            1=1
            {machine_id_condition}
            {start_date_condition}
            {end_date_condition}
            {package_updates_condition}
        ORDER BY created_at DESC
    """

    data = DB().fetch_all(query, params=params)

    if data is None or data == []:
        return Response(status_code=204)  # No-Content

    return {'success': True, 'data': data}

@app.get('/v1/system-logs')
async def get_system_logs(
    level: Literal['error', 'warning'] | None = None, # None returns all levels
    # Endpoint without user restriction on DB. But authenticate() must be present to check if route is allowed in general
    user: User = Depends(authenticate) # pylint: disable=unused-argument
    ) -> dict[str, Any]:

    query = 'SELECT id, title, LEFT(message, %s), level, created_at, LENGTH(message) > %s, label FROM system_logs'
    params = [MAX_LOG_CHARS, MAX_LOG_CHARS]
    if level is not None:
        query = f"{query} WHERE level = %s"
        params.append(level)

    data = DB().fetch_all(query, params)
    if data is None or data == []:
        return Response(status_code=204)
    return {'success': True, 'data': data}

# Per-day counts of errors and warnings, split by label. Only spans the warning retention window, as older warnings
# are deleted by cron/delete_expired_system_logs.py and would make the chart look like warnings dropped to zero.
# Returns:
#   days: every day of the window
#   counts: [day, label, errors, warnings] only for day/label combinations that have logs. The frontend fills in zeros
@app.get('/v1/system-logs/stats')
async def get_system_logs_stats(
    # Endpoint without user restriction on DB. But authenticate() must be present to check if route is allowed in general
    user: User = Depends(authenticate) # pylint: disable=unused-argument
    ) -> dict[str, Any]:

    days = error_helpers.get_system_logs_warning_retention_days()

    window = DB().fetch_all('''
        SELECT day::date
        FROM generate_series(current_date - (%s::int - 1), current_date, interval '1 day') AS day
        ORDER BY day ASC
    ''', [days])

    counts = DB().fetch_all('''
        SELECT
            created_at::date AS day,
            label,
            COUNT(*) FILTER (WHERE level = 'error'),
            COUNT(*) FILTER (WHERE level = 'warning')
        FROM system_logs
        WHERE created_at >= current_date - (%s::int - 1)
        GROUP BY day, label
        ORDER BY day ASC, label ASC
    ''', [days])

    return {'success': True, 'data': {'days': [row[0] for row in window], 'counts': counts}}

@app.put('/v1/system-log')
async def update_system_log(
    log: SystemLogDelete,
    # Endpoint without user restriction on DB. But authenticate() must be present to check if route is allowed in general
    user: User = Depends(authenticate), # pylint: disable=unused-argument
    ) -> Response:

    if log.action != 'delete':
        raise HTTPException(status_code=422, detail=f"Unsupported action: {log.action}")

    query = 'DELETE FROM system_logs WHERE id = %s RETURNING id'
    deleted = DB().fetch_one(query, params=[log.log_id])

    if not deleted:
        raise HTTPException(status_code=404, detail='System log entry not found')

    return Response(status_code=202)


if GlobalConfig().config.get('activate_scenario_runner', False):
    from api import scenario_runner
    app.include_router(scenario_runner.router)

if GlobalConfig().config.get('activate_eco_ci', False):
    from api import eco_ci
    app.include_router(eco_ci.router)

if GlobalConfig().config.get('activate_power_hog', False):
    from api import power_hog
    app.include_router(power_hog.router)

if GlobalConfig().config.get('activate_carbon_db', False):
    from api import carbondb
    app.include_router(carbondb.router)

if GlobalConfig().config.get('activate_ai_optimisations', False):
    from ee.api import ai_optimisations
    app.include_router(ai_optimisations.router)

if GlobalConfig().config.get('activate_software_view', False):
    from api import software
    app.include_router(software.router)


if __name__ == '__main__':
    app.run() # pylint: disable=no-member
