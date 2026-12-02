import sys
import orjson
from fastapi import HTTPException

from api import api_helpers
from lib.user import User


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser()

    parser.add_argument(
        'ids', type=str, help='Ids as comma separated list')
    parser.add_argument(
        '--user-id', type=int, default=1, help='User whose visibility rights are applied. Default: 1')
    parser.add_argument(
        '--force-mode', type=str, default=None, help='Force a comparison mode like in /v1/compare. E.g. machine_ids')
    args = parser.parse_args()

    ids = args.ids.split(',')
    user = User(args.user_id)

    try:
        case, comparison_db_key = api_helpers.determine_comparison_case(user, ids, force_mode=args.force_mode)
    except HTTPException as exc:
        sys.exit(f"{exc.status_code}: {exc.detail}")
    except (RuntimeError, ValueError) as exc:
        sys.exit(str(exc))

    if case == 'Table':
        sys.exit('Compare cannot handle this set of IDs directly. The frontend would redirect to compare-simple.html')

    comparison_details = api_helpers.get_comparison_details(user, ids, comparison_db_key)
    phase_stats = api_helpers.get_phase_stats(user, ids)
    if not phase_stats:
        sys.exit('No phase stats found for these IDs')

    phase_stats_object = api_helpers.get_phase_stats_object(phase_stats, case, comparison_details)
    phase_stats_object = api_helpers.add_phase_stats_statistics(phase_stats_object)

    # orjson like the API, as comparison_details contains datetime objects that json.dumps cannot serialize
    print(orjson.dumps(phase_stats_object, option=orjson.OPT_INDENT_2).decode()) # pylint: disable=no-member
