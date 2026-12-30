"""처방 통계 되돌리기: 통계 파일을 반영하기 직전의 처방 통계(usage_imports·usage)를 최근 KEEP번까지 보관."""
import json
import os
import zlib

from . import calc, db

KEEP = 10
IC, UC = ("id", "start", "end", "filename", "created_at"), ("import_id", "code", "qty", "price", "amount", "patients")


def _state(conn, before=None):
    """지금의 처방 통계 전체. before를 주면 그 번호보다 먼저 올린 것만."""
    cond = (lambda c: f" WHERE {c}<{int(before)}") if before is not None else (lambda c: "")
    return {"i": [list(r) for r in conn.execute(f"SELECT {','.join(IC)} FROM usage_imports{cond('id')}")],
            "u": [list(r) for r in conn.execute(f"SELECT {','.join(UC)} FROM usage{cond('import_id')}")]}


def _add(conn, state, **kw):
    kw["data"] = zlib.compress(json.dumps(state, ensure_ascii=False).encode())
    conn.execute(f"INSERT INTO usage_snaps({','.join(kw)}) VALUES ({','.join('?' * len(kw))})", tuple(kw.values()))


def snapshot(conn, start, end, filename, n, replaced):
    """통계를 반영하기 직전에 부름. 커밋은 부르는 쪽(import_stats)에서 반영과 함께."""
    conn.execute("DELETE FROM usage_snaps WHERE undone=1 OR kind='cancel'")  # 새로 올리면 '되돌리기 취소'는 끝
    _add(conn, _state(conn), kind="import", at=db.now(), start=start, end=end, filename=filename, n=n,
         replaced=", ".join(f"{o['start']}~{o['end']}" for o in replaced))
    conn.execute("""DELETE FROM usage_snaps WHERE kind='import' AND id NOT IN
                    (SELECT id FROM usage_snaps WHERE kind='import' ORDER BY id DESC LIMIT ?)""", (KEEP,))


def backfill():
    """이 기능 전에 올린 파일도 뺄 수 있게 시점을 만들어 둠. 그때 바뀌어 지워진 통계는 남아 있지 않아 못 살림."""
    if db.one("SELECT 1 FROM usage_snaps"):
        return
    conn = db.connect()
    for im in reversed(db.q("SELECT * FROM usage_imports ORDER BY id DESC LIMIT ?", (KEEP,))):
        n = db.one("SELECT COUNT(*) AS n FROM usage WHERE import_id=?", (im["id"],))["n"]
        _add(conn, _state(conn, im["id"]), kind="old", at=im["created_at"], start=im["start"], end=im["end"],
             filename=im["filename"], n=n, replaced="")
    conn.execute("UPDATE usage_snaps SET kind='import', old=1 WHERE kind='old'")
    conn.commit()


def points():
    return [dict(r) for r in db.q("""SELECT id, at, start, end, filename, n, replaced, undone, old FROM usage_snaps
                                     WHERE kind='import' ORDER BY id DESC""")]


def _put(conn, state):
    conn.execute("DELETE FROM usage")
    conn.execute("DELETE FROM usage_imports")
    conn.executemany(f"INSERT INTO usage_imports({','.join(IC)}) VALUES (?,?,?,?,?)", state["i"])
    conn.executemany(f"INSERT INTO usage({','.join(UC)}) VALUES (?,?,?,?,?,?)", state["u"])


def _load(sid):
    s = db.one("SELECT data FROM usage_snaps WHERE id=? AND kind='import' AND undone=0", (sid,))
    if not s:
        raise ValueError("되돌릴 시점을 찾지 못했어요. 화면을 새로고침해 주세요.")
    return json.loads(zlib.decompress(s["data"]))


def preview(sid):
    """되돌리면 무엇이 빠지고 살아나는지, 재고가 어떻게 바뀌는지. 실제로는 아무것도 바꾸지 않음."""
    from .importers import short_name
    state = _load(sid)
    conn = db.connect()
    now = {r["id"]: f"{r['start']}~{r['end']}" for r in db.q("SELECT id, start, end FROM usage_imports ORDER BY id")}
    then = {r[0]: f"{r[1]}~{r[2]}" for r in state["i"]}
    before = {r["code"]: r["est"] for r in calc.drug_rows()}
    try:
        _put(conn, state)
        after = calc.drug_rows()
    finally:
        conn.rollback()
    rows = [{"name": short_name(r["name"]), "unit": r["unit"] or "정", "a": before.get(r["code"]), "b": r["est"]} for r in after
            if r["est"] is not None and abs(r["est"] - (before.get(r["code"]) or 0)) > 1e-6]
    rows.sort(key=lambda r: -abs(r["b"] - (r["a"] or 0)))
    return {"out": [v for k, v in now.items() if k not in then], "back": [v for k, v in then.items() if k not in now], "rows": rows}


def undo(sid):
    state = _load(sid)
    conn = db.connect()
    try:
        if not conn.execute("SELECT 1 FROM usage_snaps WHERE kind='cancel'").fetchone():  # 이어서 더 되돌려도 취소는 맨 처음 상태로
            _add(conn, _state(conn), kind="cancel", at=db.now())
        _put(conn, state)
        conn.execute("UPDATE usage_snaps SET undone=1 WHERE kind='import' AND id>=?", (sid,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    _forget_read_files()


def cancel():
    s = db.one("SELECT data FROM usage_snaps WHERE kind='cancel'")
    if not s:
        raise ValueError("취소할 되돌리기가 없어요.")
    conn = db.connect()
    try:
        _put(conn, json.loads(zlib.decompress(s["data"])))
        conn.execute("DELETE FROM usage_snaps WHERE kind='cancel'")
        conn.execute("UPDATE usage_snaps SET undone=0")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _forget_read_files():
    """'읽음' 폴더의 원본을 다시 꺼내 넣으면 읽히게 함. 못 옮기고 폴더에 남아 있는 파일은 계속 기억(바로 다시 읽히면 안 됨)."""
    try:
        here = set(os.listdir(db.get_setting("watch_dir").strip() or "?"))
        seen = json.loads(db.get_setting("watch_seen") or "[]")
    except (OSError, ValueError):
        return
    db.set_setting("watch_seen", json.dumps([s for s in seen if s.split("|")[0] in here], ensure_ascii=False))
