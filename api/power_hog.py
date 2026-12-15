from typing import Any, List
import base64
import zlib
from datetime import date, timedelta, datetime

from pydantic import ValidationError
from pydantic_core import from_json

from fastapi import APIRouter, Response, Depends, Request, HTTPException
from fastapi.responses import JSONResponse

from api.api_helpers import authenticate, get_connecting_ip, replace_nan_with_zero, FUTURE_TIMESTAMP_TOLERANCE_S
from api.object_specifications import HogMeasurement, SimplifiedMeasurement

from lib.user import User
from lib.db import DB
from lib.global_config import GlobalConfig

router = APIRouter()

@router.post('/v1/hog/add', deprecated=True)
def old_v1_hog_add_endpoint() -> Response:
    return JSONResponse({'success': False, 'err': 'This endpoint is deprecated. Please migrate to /v2/hog/add'}, status_code=410)

@router.post('/v2/hog/add')
async def add_hog(
    request: Request,
    measurements: List[HogMeasurement],
    user: User = Depends(authenticate) # pylint: disable=unused-argument
    ) -> Response:

    current_time_ms = int(datetime.now().timestamp() * 1000)

    # All measurements of a request are committed atomically: if one fails validation
    # or the timestamp guard, previously processed measurements in this same request
    # must not remain inserted.
    with DB().transaction_cursor() as cur:
        for measurement in measurements:
            decoded_data = base64.b64decode(measurement.data)
            decompressed_data = zlib.decompress(decoded_data)
            measurement_data = from_json(decompressed_data, allow_inf_nan=False) # bare NaN/Infinity tokens are no valid JSON

            # For some reason we sometimes get NaN in the data.
            measurement_data = replace_nan_with_zero(measurement_data)

            # Validate measurement data
            try:
                validated_measurement = SimplifiedMeasurement(**measurement_data)
            except ValidationError as exc:
                print('Caught Exception in Measurement()', exc.__class__.__name__, exc)
                print('Hog parsing error. Missing expected, but non critical key', str(exc))
                # Output is extremely verbose. Please only turn on if debugging manually
                # print(f"Errors are: {exc.errors()}")
                raise HTTPException(status_code=422, detail=f"Invalid measurement data: {str(exc)}") from exc

            merge_window = GlobalConfig().config['cluster']['carbondb_merge_window_days']
            if validated_measurement.timestamp < current_time_ms - merge_window * 24 * 60 * 60 * 1000:
                raise HTTPException(status_code=422, detail=f"Power Hog is configured to not accept values older than {merge_window} days. Your timestamp was: {validated_measurement.timestamp}")
            if validated_measurement.timestamp > current_time_ms + FUTURE_TIMESTAMP_TOLERANCE_S * 1_000: # milliseconds
                raise HTTPException(status_code=422, detail=f"Power Hog does not accept timestamps in the future. Your timestamp was: {validated_measurement.timestamp}. API timestamp was: {current_time_ms}")

            query_measurement = """
            INSERT INTO hog_simplified_measurements (
                user_id,
                machine_uuid,
                timestamp,
                timezone,
                carbon_intensity_g,
                combined_energy_uj,
                cpu_energy_uj,
                gpu_energy_uj,
                ane_energy_uj,
                energy_impact,
                operational_carbon_ug,
                hw_model,
                elapsed_ns,
                embodied_carbon_ug,
                thermal_pressure,
                ip_address
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """

            # Operational carbon is energy * grid intensity. Without a grid intensity the client cannot have calculated it, so any
            # transmitted value is not usable. It must stay NULL and not 0, as cron/backfill_carbon_intensity.py only fills NULL values
            # once the carbon intensity is known. A 0 would be kept forever
            if validated_measurement.grid_intensity_cog is None or validated_measurement.operational_carbon_g is None:
                operational_carbon_ug = None
            else:
                operational_carbon_ug = validated_measurement.operational_carbon_g * 1_000_000 # Convert to micrograms
            validated_embodied_carbon_g = validated_measurement.embodied_carbon_g or 0.0


            params_measurement = (
                user._id,
                validated_measurement.machine_uuid,
                validated_measurement.timestamp,
                validated_measurement.timezone,
                validated_measurement.grid_intensity_cog,
                validated_measurement.combined_energy_mj * 1000, # Convert to microjoules
                validated_measurement.cpu_energy_mj * 1000,
                validated_measurement.gpu_energy_mj * 1000,
                validated_measurement.ane_energy_mj * 1000,
                validated_measurement.energy_impact,
                operational_carbon_ug,
                validated_measurement.hw_model,
                validated_measurement.elapsed_ns,
                validated_embodied_carbon_g * 1_000_000, # Convert to micrograms
                validated_measurement.thermal_pressure,
                get_connecting_ip(request)
            )
            cur.execute(query_measurement, params_measurement)
            measurement_db_id = cur.fetchone()[0]

            query_top_process = """
                INSERT INTO hog_top_processes (
                    measurement_id,
                    name,
                    energy_impact,
                    cputime_ms
                )
                VALUES (%s, %s, %s, %s)
            """

            for process in validated_measurement.top_processes:
                name = process.get('name')
                energy_impact = process.get('energy_impact')
                cputime_ms = process.get('cputime_ms')

                if measurement_db_id is None or name is None or energy_impact is None or cputime_ms is None:
                    raise ValueError(f"None value found: measurement_db_id={measurement_db_id}, "
                                    f"name={name}, energy_impact={energy_impact}, cputime_ms={cputime_ms}")

                cur.execute(query_top_process, (measurement_db_id, name, energy_impact, cputime_ms))

    return Response(status_code=202)

@router.get('/v2/hog/top_processes')
async def hog_get_top_processes() -> dict[str, Any]:
    query = """
        SELECT
            name,
            (SUM(energy_impact)::bigint) AS total_energy_impact
        FROM
            hog_top_processes
        GROUP BY
            name
        ORDER BY
            total_energy_impact DESC
        LIMIT 10;
    """
    data = DB().fetch_all(query)

    if data is None:
        data = []

    query = """
        SELECT COUNT(DISTINCT machine_uuid) FROM hog_simplified_measurements;
    """

    machine_count = DB().fetch_one(query)[0]

    return {'success': True, 'process_data': data, 'machine_count': machine_count}


@router.get('/v2/hog/details')
async def user_detail(
    user: User = Depends(authenticate),
    start_date: date | None = None,
    end_date: date | None = None,
) -> dict[str, Any]:
    if start_date is None:
        start_epoch = int((datetime.combine(date.today(), datetime.min.time()) - timedelta(days=30)).timestamp() * 1000)
    else:
        start_epoch = int(datetime.combine(start_date, datetime.min.time()).timestamp() * 1000)

    if end_date is None:
        end_epoch = int(datetime.combine(date.today(), datetime.max.time()).timestamp() * 1000)
    else:
        end_epoch = int(datetime.combine(end_date, datetime.max.time()).timestamp() * 1000)

    sums_query = """
        SELECT
            COALESCE(SUM(combined_energy_uj), 0)::bigint       AS total_combined_energy,
            COALESCE(SUM(cpu_energy_uj), 0)::bigint            AS total_cpu_energy,
            COALESCE(SUM(gpu_energy_uj), 0)::bigint            AS total_gpu_energy,
            COALESCE(SUM(ane_energy_uj), 0)::bigint            AS total_ane_energy,
            COALESCE(SUM(energy_impact), 0)::bigint            AS total_energy_impact,
            COALESCE(SUM(operational_carbon_ug), 0)::float     AS total_operational_carbon,
            COALESCE(SUM(embodied_carbon_ug), 0)::float        AS total_embodied_carbon
        FROM hog_simplified_measurements
        WHERE timestamp >= %s AND timestamp <= %s AND user_id = %s
    """
    sums_data = DB().fetch_one(sums_query, (start_epoch, end_epoch, user._id))

    if sums_data is None:
        sums_data = [0] * 7

    sums_dict = {
        'total_combined_energy_uj':     sums_data[0],
        'total_cpu_energy_uj':          sums_data[1],
        'total_gpu_energy_uj':          sums_data[2],
        'total_ane_energy_uj':          sums_data[3],
        'total_energy_impact':          sums_data[4],
        'total_operational_carbon_ug':  sums_data[5],
        'total_embodied_carbon_ug':   sums_data[6],
    }

    # ----------------------------------------------------------
    # This will be very slow if the data becomes large. We will need a script that compresses old data.
    # ----------------------------------------------------------
    processes_query = """
        SELECT
            p.name,
            SUM(p.energy_impact)::bigint AS total_energy_impact
        FROM hog_top_processes p
        INNER JOIN hog_simplified_measurements m
            ON p.measurement_id = m.id
        WHERE m.timestamp >= %s AND m.timestamp <= %s  AND user_id = %s
        GROUP BY p.name
        ORDER BY total_energy_impact DESC
        LIMIT 100
    """
    process_data = DB().fetch_all(processes_query, (start_epoch, end_epoch, user._id))
    if process_data is None:
        process_data = []

    return {
        'success': True,
        'process_data': process_data,
        **sums_dict,
    }


# @router.get('/v2/hog/details')
# async def user_detail(
#     user: User = Depends(authenticate),
#     start_date: date | None = None, end_date: date | None = None,
#     ):

#     print(start_date, end_date)
#     if start_date is None:
#         start_epoch = int((datetime.combine(date.today(), datetime.min.time()) - timedelta(days=30)).timestamp() * 1000)
#     else:
#         start_epoch = int(datetime.combine(start_date, datetime.min.time()).timestamp() * 1000)

#     if end_date is None:
#         end_epoch = int(datetime.combine(date.today(), datetime.max.time()).timestamp() * 1000)
#     else:
#         end_epoch = int(datetime.combine(end_date, datetime.max.time()).timestamp() * 1000)


#     query = """
#         SELECT
#             name,
#             (SUM(energy_impact)::bigint) AS total_energy_impact
#         FROM
#             hog_top_processes
#         WHERE
#             timestamp >= %s AND timestamp <= %s
#         GROUP BY
#             name
#         ORDER BY
#             total_energy_impact DESC
#         LIMIT 100;
#     """
#     data = DB().fetch_all(query, (start_epoch, end_epoch))

#     if data is None:
#         data = []

#     query = """
#         SELECT COUNT(DISTINCT machine_uuid) FROM hog_simplified_measurements;
#     """

#     machine_count = DB().fetch_one(query)[0]

#     return {'success': True, 'process_data': data, 'machine_count': machine_count}


@router.get('/v1/hog/insights')
async def get_insights(user: User = Depends(authenticate)) -> dict[str, Any]:

    query = '''
            SELECT COUNT(id), DATE(MIN(created_at))
            FROM hog_simplified_measurements
            WHERE (TRUE = %s OR user_id = ANY(%s::int[]))
    '''

    params = (user.is_super_user(), user.visible_users())
    data = DB().fetch_one(query, params=params)

    if data is None:
        return Response(status_code=204) # No-Content

    return {'success': True, 'data': data}
