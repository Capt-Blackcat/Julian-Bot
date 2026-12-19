"""Поиск по структурированному аудиту и одноразовый откат локальных операций."""

import json
import sqlite3
import time

from .domain import (
    UserError,
    clean_entry,
    fetch_one,
    group_key,
    record_change,
    validate_dependencies,
)

CATEGORIES = {
    "create": "Создание",
    "edit": "Редактирование",
    "delete": "Удаление",
    "clone": "Клонирование",
    "assign": "Назначение",
    "status": "Смена статуса",
    "finish": "Завершение / отмена",
    "publish": "Публикация / рассылка",
    "reputation": "Явка / репутация / санкции",
    "settings": "Настройки / роли",
    "restore": "Восстановление",
}
RESTORABLE = {
    "event.archive",
    "event.edit",
    "task.edit",
    "task.archive",
    "task.move",
    "group.delete",
    "group.rename",
    "character.delete",
    "character.edit",
    "preset.edit",
    "preset.delete",
    "contribution.edit",
    "contribution.delete",
    "achievement.delete",
    "achievement.edit",
}


async def search_changes(
    db,
    *,
    author=None,
    category=None,
    kind=None,
    object_id=None,
    affected=None,
    since=None,
    until=None,
    result=None,
    query=None,
    before=None,
    limit=9,
):
    filters = ["guild_id=?"]
    params = [db.guild_id]
    for column, value in (
        ("actor_id", author),
        ("category", category),
        ("object_type", kind),
        ("object_id", object_id),
        ("result", result),
    ):
        if value is not None:
            filters.append(f"{column}=?")
            params.append(value)
    filters.append("created>=?")
    params.append(int(time.time()) - 86400 if since is None else since)
    if until is not None:
        filters.append("created<=?")
        params.append(until)
    if affected is not None:
        filters.append(
            "(json_extract(detail,'$.user_id')=? OR (object_type='member' AND object_id=?)"
            " OR EXISTS (SELECT 1 FROM json_each(detail,'$.assignees.now') WHERE value=?))"
        )
        params.extend([affected] * 3)
    if query:
        filters.append(
            "instr(lower(operation||' '||coalesce(json_extract(detail,'$.title'), '')"
            "||' '||coalesce(json_extract(detail,'$.name'),'')),lower(?))>0"
        )
        params.append(query[:100])
    if before:
        filters.append("(created,id)<(?,?)")
        params.extend(before)
    sql = "SELECT id,actor_id,category,operation,object_type,object_id,created,result FROM changes"
    return await db.rows(
        sql + " WHERE " + " AND ".join(filters) + " ORDER BY created DESC,id DESC LIMIT ?",
        (*params, min(max(limit, 1), 50)),
    )


async def original(conn, guild_id, action_id):
    row = await fetch_one(
        conn,
        "SELECT c.*,i.undo_days FROM changes c JOIN instance i ON i.guild_id=c.guild_id "
        "WHERE c.id=? AND c.guild_id=?",
        (action_id, guild_id),
    )
    if not row or row["operation"] not in RESTORABLE:
        raise UserError("У действия нет доступного отката.")
    if row["created"] + row["undo_days"] * 86400 <= int(time.time()):
        raise UserError("Срок восстановления истёк.")
    if row["operation"] in ("event.edit", "task.edit"):
        details = json.loads(row["detail"])
        fields = set(details) - {"task"}
        if not fields or not fields <= {"title", "description", "deadline"}:
            raise UserError("Действие меняло связи или состояние и недоступно для отката.")
    if await fetch_one(conn, "SELECT 1 FROM undone WHERE original_id=?", (action_id,)):
        raise UserError("Действие уже восстановлено.")
    latest = await fetch_one(
        conn,
        "SELECT id FROM changes WHERE object_type=? AND object_id=? ORDER BY revision DESC LIMIT 1",
        (row["object_type"], row["object_id"]),
    )
    if latest["id"] != action_id:
        raise UserError("Объект изменился после этого действия.")
    return row


async def restore_tree(conn, row, detail):
    ids = detail["tasks"]
    if not ids or len(ids) > 500:
        raise UserError("Набор задач превышает допустимый размер восстановления.")
    marks = ",".join("?" for _ in ids)
    tasks = await conn.execute_fetchall(
        f"SELECT * FROM tasks WHERE id IN ({marks}) AND archived=1", ids
    )
    if len(tasks) != len(ids):
        raise UserError("Связанные задачи изменились.")
    parent_event = await fetch_one(
        conn, "SELECT id,state FROM events WHERE id=? AND archived=0", (tasks[0]["event_id"],)
    )
    if not parent_event or parent_event["state"] in ("done", "canceled"):
        raise UserError("Сначала открой связанное событие.")
    if await fetch_one(
        conn,
        f"SELECT 1 FROM changes WHERE object_type='task' AND id>? AND object_id IN ({marks})",
        (row["id"], *ids),
    ):
        raise UserError("Связанные задачи изменились.")
    for task in tasks:
        for linked in (task["parent_id"], task["depends_on"]):
            if (
                linked
                and linked not in ids
                and not await fetch_one(
                    conn, "SELECT 1 FROM tasks WHERE id=? AND archived=0", (linked,)
                )
            ):
                raise UserError("Сначала восстанови связанные задачи.")
    await conn.execute(f"UPDATE tasks SET archived=0 WHERE id IN ({marks})", ids)
    await validate_dependencies(conn, parent_event["id"])


SNAPSHOTS = {
    "character": ("characters", "id", "user_id name name_key emoji story revision quote status"),
    "preset": ("profile_presets", "id", "user_id name name_key layout"),
    "contribution": ("contribution_types", "id", "name name_key emoji archived legacy_key"),
    "achievement": ("achievements", "id", "name name_key emoji created_by archived"),
}


async def apply_restore(db, action_id, actor, reason):
    reason = clean_entry(reason, 240, "Причина")
    async with db.transaction() as conn:
        row = await original(conn, db.guild_id, action_id)
        pk = row["object_id"]
        op = row["operation"]
        detail = json.loads(row["detail"])
        if op == "task.move":
            from .task_move import undo_move

            await undo_move(conn, detail, actor)
        elif op == "task.archive":
            await restore_tree(conn, row, detail)
        elif op == "event.archive":
            valid = await fetch_one(
                conn,
                "SELECT 1 FROM events e JOIN event_groups l ON l.event_id=e.id "
                "JOIN groups g ON g.id=l.group_id WHERE e.id=? AND e.archived=1 AND g.archived=0 "
                "AND e.discord_id IS NULL",
                (pk,),
            )
            if not valid:
                raise UserError("Нужно локальное событие с действующей группой.")
            await conn.execute("UPDATE events SET archived=0 WHERE id=?", (pk,))
        elif op in ("task.edit", "event.edit"):
            table = "tasks" if op == "task.edit" else "events"
            values = {
                k: v["was"] for k, v in detail.items() if k in ("title", "description", "deadline")
            }
            if op == "event.edit":
                event = await fetch_one(
                    conn, "SELECT discord_id FROM events WHERE id=? AND archived=0", (pk,)
                )
                if not event or event["discord_id"] is not None:
                    raise UserError("Изменения опубликованного события обратимы только вручную.")
            fields = ",".join(f"{key}=?" for key in values)
            result = await conn.execute(
                f"UPDATE {table} SET {fields} WHERE id=? AND archived=0", (*values.values(), pk)
            )
            if not result.rowcount:
                raise UserError("Объект недоступен.")
        elif op.startswith("group."):
            group = await fetch_one(conn, "SELECT * FROM groups WHERE id=?", (pk,))
            if not group:
                raise UserError("Группа недоступна.")
            name = detail["name"]["was"] if op == "group.rename" else group["name"]
            key = group_key(name)
            if await fetch_one(
                conn, "SELECT 1 FROM groups WHERE name_key=? AND id!=? AND archived=0", (key, pk)
            ):
                raise UserError("Название уже занято.")
            if op == "group.delete":
                for event in detail.get("events", []):
                    valid = await fetch_one(
                        conn,
                        "SELECT 1 FROM event_groups m JOIN groups g ON g.id=m.group_id "
                        "WHERE m.event_id=? AND g.side=? AND g.archived=0",
                        (event, group["side"]),
                    )
                    if not valid:
                        raise UserError("Сторона или привязки связанного события изменились.")
                    await conn.execute(
                        "INSERT INTO event_groups(event_id,group_id) VALUES(?,?)", (event, pk)
                    )
            await conn.execute(
                "UPDATE groups SET archived=0,name=?,name_key=? WHERE id=?", (name, key, pk)
            )
            if op == "group.delete" and detail.get("native_import"):
                result = await conn.execute(
                    "UPDATE instance SET native_group_id=? WHERE id=1 AND native_group_id IS NULL",
                    (pk,),
                )
                if not result.rowcount:
                    raise UserError("Выбран другой источник импорта Discord.")
        else:
            table, id_column, columns = SNAPSHOTS[row["object_type"]]
            keys = columns.split()
            before = detail["before"]
            if row["object_type"] == "character":
                current = await fetch_one(conn, "SELECT status FROM characters WHERE id=?", (pk,))
                if current and current["status"] == "dead":
                    from .profiles import DEAD_WARNING

                    raise UserError(DEAD_WARNING)
                before = {"quote": "", "status": "alive"} | before
            values = tuple(before[k] for k in keys)
            try:
                if op.endswith(".delete") and row["object_type"] not in (
                    "contribution",
                    "achievement",
                ):
                    names = ", ".join([id_column, *keys])
                    marks = ", ".join(["?"] * (1 + len(keys)))
                    await conn.execute(
                        f"INSERT INTO {table}({names}) VALUES({marks})", (pk, *values)
                    )
                else:
                    assignments = ", ".join(f"{key}=?" for key in keys)
                    updated = await conn.execute(
                        f"UPDATE {table} SET {assignments} WHERE {id_column}=?", (*values, pk)
                    )
                    if not updated.rowcount:
                        raise UserError("Объект недоступен.")
            except sqlite3.IntegrityError as exc:
                raise UserError("Восстановление конфликтует с существующей записью.") from exc
        await conn.execute(
            "INSERT INTO undone(original_id,actor_id,reason) VALUES(?,?,?)",
            (action_id, actor, reason),
        )
        await record_change(
            conn,
            actor,
            "restore",
            "change.undo",
            row["object_type"],
            pk,
            {"action_id": action_id, "reason": reason},
        )
        if op == "task.move":
            return {detail["source"]["id"], detail["target"]["id"]}


async def prune_audit(db):
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM queue_history WHERE changed_at<unixepoch()-86400")
        await conn.execute(
            "UPDATE changes SET actor_id=NULL,category='',operation='revision',detail='{}',"
            "correlation='' WHERE id IN (SELECT c.id FROM changes c JOIN instance i "
            "ON i.guild_id=c.guild_id WHERE c.operation!='revision' AND "
            "c.created<=unixepoch()-86400*i.undo_days LIMIT 200)"
        )
        await conn.execute(
            "DELETE FROM changes WHERE operation='revision' AND EXISTS "
            "(SELECT 1 FROM changes newer WHERE newer.object_type=changes.object_type "
            "AND newer.object_id=changes.object_id AND newer.id>changes.id)"
        )
        await conn.execute(
            "DELETE FROM journal_outbox WHERE status='uncertain' AND created<unixepoch()-86400*30"
        )
        await conn.execute("DELETE FROM undone WHERE original_id NOT IN (SELECT id FROM changes)")
        await conn.execute(
            "DELETE FROM task_links WHERE token IN "
            "(SELECT token FROM task_links WHERE expires<unixepoch() LIMIT 200)"
        )
        await conn.execute(
            "DELETE FROM deliveries WHERE id IN (SELECT id FROM deliveries "
            "WHERE created<unixepoch()-86400*90 "
            "AND status NOT IN ('queued','sending') LIMIT 200)"
        )
        await conn.execute(
            "DELETE FROM character_creations WHERE id IN (SELECT id FROM character_creations "
            "WHERE created<unixepoch()-86400*7 LIMIT 200)"
        )
