"""Master CLI의 조회 명령을 기존 렌더러와 읽기 전용 DB에 연결한다."""

from __future__ import annotations

import argparse

from tubearchive.app.cli.status import cmd_status, cmd_status_detail
from tubearchive.app.queries.catalog import (
    CATALOG_STATUS_SENTINEL,
    cmd_catalog,
    normalize_status_filter,
)
from tubearchive.app.queries.project import cmd_project_detail, cmd_project_list
from tubearchive.app.queries.stats import cmd_stats
from tubearchive.infra.db.read_only import read_only_database_session


def run_audio_master_query(args: argparse.Namespace) -> bool:
    """조회 옵션이 있으면 기존 우선순위로 처리하고, 없으면 DB 접근 없이 False를 반환한다."""
    catalog_requested = (
        args.catalog
        or args.search is not None
        or args.device is not None
        or normalize_status_filter(args.status) is not None
    )
    if not (
        args.project_list
        or args.project_detail is not None
        or args.status_detail is not None
        or args.status == CATALOG_STATUS_SENTINEL
        or args.stats
        or catalog_requested
    ):
        return False

    with read_only_database_session() as conn:
        if args.project_list:
            cmd_project_list(output_json=args.json, connection=conn)
        elif args.project_detail is not None:
            cmd_project_detail(args.project_detail, output_json=args.json, connection=conn)
        elif args.status_detail is not None:
            cmd_status_detail(args.status_detail, connection=conn)
        elif args.status == CATALOG_STATUS_SENTINEL:
            cmd_status(connection=conn)
        elif args.stats:
            cmd_stats(conn, period=args.period)
        else:
            cmd_catalog(args, connection=conn)
    return True
