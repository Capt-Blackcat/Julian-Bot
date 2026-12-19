"""Конструктор профиля и бронирование отправок."""

import json
from datetime import datetime

from .community_db import enqueue
from .domain import UserError, allocate_id, clean_entry, fetch_one, group_key, record_change

SECTIONS = {
    "репутация": ("reputation", None),
    "статистика": ("counts", 5),
    "персонажи": ("characters", 5),
    "события": ("events", 10),
    "ачивки": ("achievements", 10),
    "звёзды": ("kudos", 5),
}


DEFAULT_SECTIONS = ("репутация", "статистика", "ачивки", "звёзды", "персонажи")


def parse_layout(text):
    sections = []
    for spec in filter(str.strip, text.split(",")):
        name, *values = spec.strip().casefold().split(maxsplit=1)
        if name not in SECTIONS or any(s[0] == name for s in sections):
            raise UserError("Укажи уникальные разделы через запятую.")
        _, limit = SECTIONS[name]
        picked = []
        if values:
            try:
                picked = [int(i) for i in values[0].split()]
            except ValueError as exc:
                raise UserError("После названия раздела перечисли ID элементов.") from exc
            if (
                not limit
                or name == "статистика"
                or len(set(picked)) != len(picked)
                or len(picked) > limit
            ):
                raise UserError("Слишком много ID или раздел не поддерживает выбор элементов.")
        sections.append((name, picked))
    return sections


def select_fields(snapshot, layout):
    result = {k: [] for k in ("characters", "events", "achievements", "kudos")}
    result.update(
        counts={},
        user_id=snapshot["user_id"],
        labels=snapshot.get("labels", {}),
        reputation=snapshot["reputation"],
        layout=[],
    )
    for section, ids in layout:
        key, limit = SECTIONS[section]
        result["layout"].append(key)
        if key == "reputation":
            result["public_violations"] = snapshot.get("public_violations", "")
            continue
        if key == "counts":
            result[key] = {k: v for k, v in snapshot[key].items() if v}
        elif ids:
            lookup = {r["id"]: r for r in snapshot[key]}
            result[key] = [lookup[i] for i in ids if i in lookup]
        else:
            result[key] = snapshot[key][:limit] if key == "events" else snapshot[key]
    return result


async def save_preset(db, user, name, layout, *, replace=False, delete=False):
    key = group_key(clean_entry(name, 50, "Название пресета"))
    async with db.transaction() as conn:
        old = await fetch_one(
            conn, "SELECT * FROM profile_presets WHERE user_id=? AND name_key=?", (user, key)
        )
        if delete:
            if not old:
                raise UserError("Пресет не найден.")
            await conn.execute("DELETE FROM profile_presets WHERE id=?", (old["id"],))
            await record_change(
                conn,
                user,
                "delete",
                "preset.delete",
                "preset",
                old["id"],
                {"before": old, "user_id": user},
            )
            return
        if old:
            if not replace:
                raise UserError("Пресет с таким именем уже есть.")
            await conn.execute(
                "UPDATE profile_presets SET name=?,layout=? WHERE id=?",
                (name, json.dumps(layout, ensure_ascii=False), old["id"]),
            )
            await record_change(
                conn, user, "edit", "preset.edit", "preset", old["id"], {"before": old}
            )
        else:
            count = await fetch_one(
                conn, "SELECT count(*) AS n FROM profile_presets WHERE user_id=?", (user,)
            )
            if count["n"] >= 10:
                raise UserError("Можно сохранить до десяти пресетов.")
            preset_id = await allocate_id(conn, "preset")
            await conn.execute(
                "INSERT INTO profile_presets(id,user_id,name,name_key,layout) VALUES(?,?,?,?,?)",
                (preset_id, user, name, key, json.dumps(layout, ensure_ascii=False)),
            )
            await record_change(
                conn, user, "create", "preset.create", "preset", preset_id, {"name": name}
            )


async def load_layout(db, user, name):
    if not name:
        return []
    row = await db.one(
        "SELECT layout FROM profile_presets WHERE user_id=? AND name_key=?", (user, group_key(name))
    )
    if not row:
        raise UserError("Пресет не найден.")
    return json.loads(row["layout"])


async def queue_share(community, token, snapshot, kind, target):
    user = snapshot["user_id"]
    day = datetime.now(community.profiles.timezone).date().isoformat()
    async with community.db.transaction() as conn:
        old = await fetch_one(conn, "SELECT user_id FROM profile_shares WHERE token=?", (token,))
        if old:
            if old["user_id"] != user:
                raise UserError("Открой свой профиль.")
            return
        counts = await conn.execute_fetchall(
            "SELECT kind,target,count(*) AS n FROM profile_shares WHERE user_id=? AND day=? "
            "AND status NOT IN ('denied','skipped') GROUP BY kind,target",
            (user, day),
        )
        if any(c["kind"] == kind and c["target"] == target and c["n"] >= 2 for c in counts):
            raise UserError("В этот канал или участнику можно отправить до двух профилей за сутки.")
        dms = {c["target"] for c in counts if c["kind"] == "dm"}
        if kind == "dm" and target not in dms and len(dms) >= 5:
            raise UserError("До пяти разных получателей ЛС за сутки.")
        cursor = await conn.execute(
            "INSERT INTO public_cards(user_id,snapshot,created) VALUES(?,?,unixepoch())",
            (user, json.dumps(snapshot, ensure_ascii=False)),
        )
        delivery = await conn.execute(
            "INSERT INTO profile_shares(token,user_id,kind,target,day,card_id) VALUES(?,?,?,?,?,?)",
            (token, user, kind, target, day, cursor.lastrowid),
        )
        await enqueue(
            conn, f"own-profile:{delivery.lastrowid}", "share_own", delivery.lastrowid, user
        )
        await record_change(
            conn,
            user,
            "publish",
            "profile.share",
            "profile",
            user,
            {"target": target, "kind": kind},
        )
