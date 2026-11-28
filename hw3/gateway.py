"""Единая точка входа и сценарий сдачи работы."""

import os
from pathlib import Path
from uuid import UUID
from urllib.parse import quote

import httpx
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, Response

app = FastAPI(title="ВышBuild")
STORE = os.getenv("STORE_URL", "http://localhost:8001")
ANALYZE = os.getenv("ANALYZE_URL", "http://localhost:8002")


# Все ошибки HTTP-вызовов переводятся в понятный ответ клиенту
async def request(service: str, method: str, url: str, **kwargs) -> httpx.Response:
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.request(method, url, **kwargs)
            response.raise_for_status()
            return response
    except httpx.TimeoutException:
        raise HTTPException(504, f"{service}: превышено время ожидания") from None
    except httpx.RequestError:
        raise HTTPException(503, f"{service} недоступен") from None
    except httpx.HTTPStatusError as error:
        code = error.response.status_code
        try:
            detail = error.response.json().get("detail", "Ошибка сервиса")
        except ValueError:
            detail = "Ошибка сервиса"
        raise HTTPException(code if code < 500 or code in (503, 504) else 502,
                            f"{service}: {detail}") from None


@app.post("/submissions", status_code=201)
async def submit(student: str = Form(...), assignment_id: str = Form(...),
                 file: UploadFile = File(...)) -> dict:
    if not student.strip() or not assignment_id.strip():
        raise HTTPException(400, "Студент и задание не должны быть пустыми")
    if any(char in assignment_id for char in "/\\") or assignment_id.strip() in (".", ".."):
        raise HTTPException(400, "Недопустимый идентификатор задания")
    content = await file.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(413, "Файл больше 10 МБ")
    response = await request("Store", "POST", f"{STORE}/submissions",
                             data={"student": student, "assignment_id": assignment_id},
                             files={"file": (file.filename or "file", content)})
    submission = response.json()
    submission_id = submission["submission_id"]
    # Если анализ не сработал, файл остаётся сохранённым и проверку можно повторить
    try:
        return await retry(UUID(submission_id))
    except HTTPException as error:
        raise HTTPException(error.status_code, {"message": error.detail,
                            "submission_id": submission_id,
                            "hint": "Файл сохранён. Повторите POST /submissions/{id}/analyze"}) from None


@app.post("/submissions/{submission_id}/analyze")
async def retry(submission_id: UUID) -> dict:
    return (await request("Analyze", "POST", f"{ANALYZE}/reports/{submission_id}")).json()


@app.get("/submissions/{submission_id}")
async def submission(submission_id: UUID) -> dict:
    return (await request("Store", "GET", f"{STORE}/submissions/{submission_id}")).json()


@app.get("/submissions/{submission_id}/artifact")
async def artifact(submission_id: UUID):
    response = await request("Store", "GET", f"{STORE}/submissions/{submission_id}/artifact")
    return Response(response.content, media_type="application/octet-stream",
                    headers={"Content-Disposition": response.headers["content-disposition"]})


@app.get("/reports/{submission_id}")
async def report(submission_id: UUID) -> dict:
    return (await request("Analyze", "GET", f"{ANALYZE}/reports/{submission_id}")).json()


@app.get("/assignments/{assignment_id}/reports")
async def reports(assignment_id: str) -> dict:
    path = quote(assignment_id.strip(), safe="")
    summary = (await request("Analyze", "GET", f"{ANALYZE}/assignments/{path}/reports")).json()
    submissions = (await request("Store", "GET", f"{STORE}/assignments/{path}/submissions")).json()
    # Сдачи без отчёта тоже видны преподавателю, но не считаются красными
    checked = {row["submission_id"] for row in summary["reports"]}
    pending = [{**row, "status": "PENDING", "success": None, "checked_at": None,
                "logs": ["Проверка ещё не завершена"]}
               for row in submissions if row["submission_id"] not in checked]
    summary["reports"].extend(pending)
    summary["reports"].sort(key=lambda row: row["created_at"])
    summary["pending"] = len(pending)
    summary["total"] = len(summary["reports"])
    return summary


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return Path(__file__).with_name("index.html").read_text(encoding="utf-8")
