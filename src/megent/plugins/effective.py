"""实际生效开关：自己的开关，再叠上所属插件的开关。"""


def skill_on_sql(alias: str) -> str:
    return (f"({alias}.enabled=1 AND ({alias}.plugin_id IS NULL OR EXISTS ("
            f"SELECT 1 FROM plugins p WHERE p.id={alias}.plugin_id AND p.enabled=1)))")


def connector_on_sql(alias: str) -> str:
    return (f"({alias}.enabled=1 AND (NOT EXISTS (SELECT 1 FROM plugin_connectors pc"
            f" WHERE pc.connector_id={alias}.id AND pc.created_by_plugin=1)"
            f" OR EXISTS (SELECT 1 FROM plugin_connectors pc JOIN plugins p ON p.id=pc.plugin_id"
            f" WHERE pc.connector_id={alias}.id AND p.enabled=1)))")
