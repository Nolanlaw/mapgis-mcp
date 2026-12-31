"""Tables tool handlers."""
from __future__ import annotations

from pydantic import Field, StrictInt
from typing import Annotated

from ..database_sources import DatabaseSource
from ..external_database import DatabaseJoinParameters, WritebackParameters
from ..table_join import JoinParameters, JoinTable


def register(runtime, tool):
    @tool
    def mapgis_table_info(file: str, expected_sha256: str, sheet: str | None = None, limit: int = 5) -> dict:
        from ..tables import table_info
        return table_info(file, expected_sha256, sheet, limit)

    @tool
    def mapgis_prepare_table_points(file: str, expected_sha256: str, parameters: dict, template: dict,
                                    request_id: str) -> dict:
        from ..tables import prepare_table_points
        return prepare_table_points(runtime.bridge, file, expected_sha256, parameters, template, request_id)

    @tool
    def mapgis_prepare_table_join(file: str, expected_sha256: str, table: JoinTable,
                                  parameters: JoinParameters, request_id: str) -> dict:
        from ..table_join import prepare_table_join
        return prepare_table_join(runtime.bridge, file, expected_sha256, table, parameters, request_id)

    @tool
    def mapgis_database_info(database: DatabaseSource,
                             limit: Annotated[StrictInt, Field(ge=0, le=1000)] = 20) -> dict:
        from ..external_database import database_info
        return database_info(runtime.bridge, database, limit)

    @tool
    def mapgis_prepare_database_join(file: str, expected_sha256: str, database: DatabaseSource,
                                     parameters: DatabaseJoinParameters, request_id: str) -> dict:
        from ..external_database import prepare_database_join
        return prepare_database_join(runtime.bridge, file, expected_sha256, database, parameters, request_id)

    @tool
    def mapgis_prepare_database_writeback(file: str, expected_sha256: str, database: DatabaseSource,
                                          parameters: WritebackParameters, request_id: str) -> dict:
        from ..external_database import prepare_database_writeback
        return prepare_database_writeback(runtime.bridge, file, expected_sha256, database, parameters, request_id)
