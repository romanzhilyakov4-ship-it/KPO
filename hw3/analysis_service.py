"""Проверка исходников и хранение отчётов."""

import ast
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

import httpx
from fastapi import FastAPI, HTTPException

app = FastAPI(title="File Analysis Service")
DATA = Path(os.getenv("DATA_DIR", "analysis_data"))
STORE = os.getenv("STORE_URL", "http://localhost:8001")
SOURCE_TYPES = {".py", ".java", ".cs", ".cpp", ".c", ".js", ".ts", ".go", ".rs"}
PROJECT_FILES = {"pom.xml", "build.gradle", "build.gradle.kts", "package.json",
                 "CMakeLists.txt", "Makefile", "Cargo.toml", "go.mod", "pyproject.toml"}
ENTRY_FILES = {"main.py", "app.py", "Main.java", "Program.cs", "main.cpp", "main.c",
               "main.go", "main.rs", "index.js", "index.ts"}


# Код не запускается: проверяются имена файлов и синтаксис Python
# Архив читается в памяти без распаковки на диск
def check_build(filename: str, content: bytes) -> tuple[bool, list[str]]:
    if not content:
        return False, ["Файл пустой"]
    logs = [f"Размер файла: {len(content)} байт"]
    try:
        if Path(filename).suffix.lower() == ".zip":
            with ZipFile(io.BytesIO(content)) as archive:
                entries = [item for item in archive.infolist() if not item.is_dir()]
                if len(entries) > 2000 or sum(item.file_size for item in entries) > 30 * 1024 * 1024:
                    return False, logs + ["Архив слишком большой после распаковки"]
                files = [(item.filename, archive.read(item)) for item in entries]
            logs.append(f"Файлов в архиве: {len(files)}")
        else:
            files = [(filename, content)]
    except (BadZipFile, RuntimeError, OSError, NotImplementedError, ValueError, ZlibError, EOFError):
        return False, logs + ["Не удалось прочитать ZIP"]
    sources = [(name, data) for name, data in files
               if PurePosixPath(name).suffix.lower() in SOURCE_TYPES and data.strip()]
    if not sources:
        return False, logs + ["Нет непустых исходников поддерживаемых языков"]
    logs.append(f"Найдено исходников: {len(sources)}")
    for name, data in sources:
        if PurePosixPath(name).suffix.lower() == ".py":
            try:
                ast.parse(data)
            except (SyntaxError, ValueError) as error:
                return False, logs + [f"Ошибка синтаксиса в {name}: {error}"]
    logs.append("Синтаксис Python проверен (если есть Python-файлы)")
    if Path(filename).suffix.lower() == ".zip":
        names = {PurePosixPath(name).name for name, data in files if data.strip()}
        if not (names & (ENTRY_FILES | PROJECT_FILES) or any(n.endswith(".csproj") for n in names)):
            return False, logs + ["Не найдена точка входа или файл сборки"]
    return True, logs + ["Эвристическая проверка пройдена"]


# Analyze получает артефакт по HTTP, доступа к диску Store у него нет
@app.post("/reports/{submission_id}")
def analyze(submission_id: UUID) -> dict:
    try:
        with httpx.Client(timeout=5) as client:
            response = client.get(f"{STORE}/submissions/{submission_id}")
            response.raise_for_status()
            metadata = response.json()
            response = client.get(f"{STORE}/submissions/{submission_id}/artifact")
            response.raise_for_status()
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 404:
            raise HTTPException(404, "Сдача или файл не найдены") from None
        raise HTTPException(502, "Store вернул ошибку") from None
    except httpx.RequestError:
        raise HTTPException(503, "Store недоступен") from None
    success, logs = check_build(metadata["filename"], response.content)
    report = {**metadata, "status": "SUCCESS" if success else "FAILED", "success": success,
              "logs": logs, "checked_at": datetime.now(timezone.utc).isoformat()}
    DATA.mkdir(parents=True, exist_ok=True)
    # Замена файла целиком не оставляет частично записанный отчёт
    temp = DATA / f"{uuid4()}.tmp"
    temp.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    temp.replace(DATA / f"{submission_id}.json")
    return report


@app.get("/reports/{submission_id}")
def get_report(submission_id: UUID) -> dict:
    path = DATA / f"{submission_id}.json"
    if not path.is_file():
        raise HTTPException(404, "Отчёт не найден")
    return json.loads(path.read_text(encoding="utf-8"))


@app.get("/assignments/{assignment_id}/reports")
def reports(assignment_id: str) -> dict:
    rows = [json.loads(path.read_text(encoding="utf-8")) for path in DATA.glob("*.json")]
    rows = sorted((row for row in rows if row["assignment_id"] == assignment_id),
                  key=lambda row: row["created_at"])
    passed = sum(row["success"] for row in rows)
    return {"assignment_id": assignment_id, "total": len(rows), "passed": passed,
            "failed": len(rows) - passed, "reports": rows}
