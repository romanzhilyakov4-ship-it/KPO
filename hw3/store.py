"""Хранение файлов и метаданных сдач."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse

app = FastAPI(title="File Storing Service")
DATA = Path(os.getenv("DATA_DIR", "store_data"))
LIMIT = 10 * 1024 * 1024


# У каждой сдачи своя папка, имя исходного файла не используется как путь
@app.post("/submissions", status_code=201)
async def save(student: str = Form(...), assignment_id: str = Form(...),
               file: UploadFile = File(...)) -> dict:
    student, assignment_id = student.strip(), assignment_id.strip()
    if not student or not assignment_id:
        raise HTTPException(400, "Студент и задание не должны быть пустыми")
    content = await file.read(LIMIT + 1)
    if len(content) > LIMIT:
        raise HTTPException(413, "Файл больше 10 МБ")
    submission_id = str(uuid4())
    folder = DATA / submission_id
    folder.mkdir(parents=True)
    metadata = {"submission_id": submission_id, "student": student,
                "assignment_id": assignment_id, "filename": file.filename or "file",
                "size": len(content), "created_at": datetime.now(timezone.utc).isoformat()}
    (folder / "artifact").write_bytes(content)
    temp = folder / "metadata.tmp"
    temp.write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
    temp.replace(folder / "metadata.json")
    return metadata


@app.get("/submissions/{submission_id}")
def get_submission(submission_id: UUID) -> dict:
    path = DATA / str(submission_id) / "metadata.json"
    if not path.is_file():
        raise HTTPException(404, "Сдача не найдена")
    return json.loads(path.read_text(encoding="utf-8"))


@app.get("/submissions/{submission_id}/artifact")
def get_artifact(submission_id: UUID):
    metadata = get_submission(submission_id)
    path = DATA / str(submission_id) / "artifact"
    if not path.is_file():
        raise HTTPException(404, "Файл не найден")
    return FileResponse(path, filename=metadata["filename"], media_type="application/octet-stream")


@app.get("/assignments/{assignment_id}/submissions")
def submissions(assignment_id: str) -> list[dict]:
    rows = [json.loads(path.read_text(encoding="utf-8"))
            for path in DATA.glob("*/metadata.json")]
    return [row for row in rows if row["assignment_id"] == assignment_id]
