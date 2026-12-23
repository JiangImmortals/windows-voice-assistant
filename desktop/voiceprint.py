"""Run the upstream HTTP API and CAM++ with a local SQLite template store."""
import asyncio
import os
import sqlite3
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from types import ModuleType

import numpy as np
import yaml

from desktop import store

enrollment_sample = ContextVar("enrollment_sample", default=None)

SOURCE = store.ROOT / "upstream/voiceprint-api"


class VoiceprintDB:
    @contextmanager
    def connect(self):
        db = sqlite3.connect(store.DATA / "voiceprints.sqlite3")
        db.execute("PRAGMA secure_delete=ON")
        try:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS embeddings(id TEXT PRIMARY KEY, vector BLOB NOT NULL)")
                db.execute("""CREATE TABLE IF NOT EXISTS samples(
                    id TEXT PRIMARY KEY REFERENCES embeddings(id) ON DELETE CASCADE, wav BLOB NOT NULL)""")
                db.execute("PRAGMA foreign_keys=ON")
                yield db
        finally:
            db.close()

    def save_voiceprint(self, speaker_id, emb):
        with self.connect() as db:
            db.execute("""INSERT INTO embeddings VALUES (?,?)
                ON CONFLICT(id) DO UPDATE SET vector=excluded.vector""",
                       (speaker_id, np.asarray(emb, dtype="<f4").tobytes()))
            sample = enrollment_sample.get()
            if sample:
                db.execute("INSERT OR REPLACE INTO samples VALUES (?,?)", (speaker_id, sample))
            else:
                db.execute("DELETE FROM samples WHERE id=?", (speaker_id,))
        return True

    def get_voiceprints(self, speaker_ids):
        with self.connect() as db:
            return {key: np.frombuffer(data, dtype="<f4") for key, data in db.execute(
                f"SELECT id, vector FROM embeddings WHERE id IN ({','.join('?' for _ in speaker_ids)})",
                speaker_ids,
            )}

    def delete_voiceprint(self, speaker_id):
        with self.connect() as db:
            return db.execute("DELETE FROM embeddings WHERE id=?", (speaker_id,)).rowcount > 0

    def sample_ids(self):
        with self.connect() as db:
            return [row[0] for row in db.execute("SELECT id FROM samples")]

    def sample(self, id_):
        with self.connect() as db:
            row = db.execute("SELECT wav FROM samples WHERE id=?", (id_,)).fetchone()
        return row[0] if row else None

    def count_voiceprints(self):
        with self.connect() as db:
            return db.execute("SELECT count(*) FROM embeddings").fetchone()[0]


def main():
    store.initialize()
    work = store.DATA / "voiceprint-runtime"
    config = work / "data/.voiceprint.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(yaml.safe_dump({
        "server": {"host": "127.0.0.1", "port": 18005, "authorization": store.voice_token()},
        "voiceprint": {"similarity_threshold": 0.4, "target_sample_rate": 16000},
    }), encoding="utf-8")
    os.chdir(work)
    sys.path.insert(0, str(SOURCE))
    database = ModuleType("app.database.voiceprint_db")
    database.voiceprint_db = VoiceprintDB()
    sys.modules[database.__name__] = database

    # Reuse the upstream API router without the public docs or permissive CORS.
    import uvicorn
    from fastapi import FastAPI, File, HTTPException, Response, UploadFile
    from app.api.dependencies import AuthorizationToken
    from app.api.v1.api import api_router

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(api_router, prefix="/voiceprint")
    from app.services.voiceprint_service import voiceprint_service

    @app.post("/voiceprint/windows/register/{id_}")
    async def register_with_sample(id_: str, _token: AuthorizationToken, file: UploadFile = File(...)):
        limit = store.CHAT_CLIP_BYTES * store.ENROLLMENT_CLIP_LIMIT + 44
        wav = await file.read(limit + 1)
        if not 1000 < len(wav) <= limit or not wav.startswith(b"RIFF"):
            raise HTTPException(422, "无效的本地声纹样本。")

        def register():
            token = enrollment_sample.set(wav)
            try:
                return voiceprint_service.register_voiceprint(id_, wav)
            finally:
                enrollment_sample.reset(token)

        return {"success": await asyncio.to_thread(register)}

    @app.get("/voiceprint/windows/samples")
    async def sample_ids(_token: AuthorizationToken):
        return {"ids": database.voiceprint_db.sample_ids()}

    @app.get("/voiceprint/windows/samples/{id_}")
    async def sample(id_: str, _token: AuthorizationToken):
        wav = database.voiceprint_db.sample(id_)
        if wav is None:
            raise HTTPException(404, "没有试听样本，请重录。")
        return Response(wav, media_type="audio/wav")
    uvicorn.run(app, host="127.0.0.1", port=18005, access_log=False)


if __name__ == "__main__":
    main()

