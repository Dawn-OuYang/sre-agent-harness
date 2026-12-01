from psycopg.errors import UniqueViolation
from pydantic import BaseModel

from .db import open_conn


class MemoryEntry(BaseModel):
    id: str
    service: str
    symptom_sig: str
    root_cause_code: str
    resolution: str
    preference_note: str = ""
    source_incident_id: str | None = None
    status: str
    superseded_by: str | None = None
    created_at: str

    @classmethod
    def from_row(cls, row):
        values = dict(row)
        for key in ("id", "source_incident_id", "superseded_by"):
            if values[key] is not None:
                values[key] = str(values[key])
        values["created_at"] = values["created_at"].isoformat()
        return cls(**values)


class MemoryStore:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def recall(self, service: str, symptom_sig: str | None = None, limit: int = 5) -> list[MemoryEntry]:
        with open_conn(self.dsn) as conn:
            rows = conn.execute(
                "SELECT * FROM mem.incident_memory WHERE service=%s AND status='active' "
                "ORDER BY (symptom_sig=%s) DESC, created_at DESC, id LIMIT %s",
                (service, symptom_sig, limit),
            ).fetchall()
        return [MemoryEntry.from_row(row) for row in rows]

    def upsert_with_override(
        self, *, service: str, symptom_sig: str, root_cause_code: str, resolution: str,
        preference_note: str = "", source_incident_id: str | None = None,
    ) -> tuple[MemoryEntry, list[str]]:
        identity = (service, symptom_sig)
        for attempt in range(2):
            try:
                with open_conn(self.dsn) as conn:
                    row = conn.execute(
                        "SELECT * FROM mem.incident_memory WHERE service=%s AND symptom_sig=%s "
                        "AND status='active' FOR UPDATE", identity,
                    ).fetchone()
                    if row:
                        entry = MemoryEntry.from_row(row)
                        if (source_incident_id and source_incident_id == entry.source_incident_id) or (
                            root_cause_code == entry.root_cause_code and resolution == entry.resolution
                            and preference_note == entry.preference_note
                        ):
                            return entry, []
                    # With no visible active row, let INSERT arbitrate concurrent first writers.
                    old = []
                    if row:
                        old = conn.execute(
                            "UPDATE mem.incident_memory SET status='superseded' WHERE service=%s "
                            "AND symptom_sig=%s AND status='active' RETURNING id", identity,
                        ).fetchall()
                    new = conn.execute(
                        "INSERT INTO mem.incident_memory (service,symptom_sig,root_cause_code,"
                        "resolution,preference_note,source_incident_id,status) "
                        "VALUES (%s,%s,%s,%s,%s,%s,'active') RETURNING *",
                        (*identity, root_cause_code, resolution, preference_note, source_incident_id),
                    ).fetchone()
                    for prior in old:
                        conn.execute(
                            "UPDATE mem.incident_memory SET superseded_by=%s WHERE id=%s",
                            (new["id"], prior["id"]),
                        )
                    return MemoryEntry.from_row(new), [str(prior["id"]) for prior in old]
            except UniqueViolation:
                if attempt:
                    raise
        raise AssertionError("unreachable")
