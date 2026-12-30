"""Do not follow external publications or revive a marked local report."""

from .vod_search_index import default_database_path, read_status

ROUTE_SCHEMA = 'loom.retained-report-route.v1'

def published_report_routes(*, work_dir, hot_roots, cold_roots, cold_database, known_reports=(), base=None, video_no=None):
    if cold_roots or cold_database:
        raise ValueError("collaboration_retained_report_unavailable")
    database = default_database_path(work_dir)
    for name, video in known_reports:
        if (base is None or name == base) and (video_no is None or video_no == video):
            status = read_status(database, name)
            if isinstance(status, dict) and status.get("retention"):
                raise ValueError("collaboration_retained_report_unavailable")
    return {}
