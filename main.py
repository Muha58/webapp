from fastapi import FastAPI, Request, Form, Depends
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from typing import Dict, Any
from fastapi import status
from google.oauth2 import service_account
from googleapiclient.discovery import build
from fastapi import status
from typing import Dict, Any


import uuid
import os
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
import requests

from sqlalchemy import create_engine, Column, Integer, String
from sqlalchemy.orm import sessionmaker, declarative_base, Session

app = FastAPI()

# Шаблоны и статика
templates = Jinja2Templates(directory="templates")
app.mount("/static", StaticFiles(directory="static"), name="static")

# ---------------- БАЗА ДАННЫХ ----------------

DATABASE_URL = "sqlite:///./app.db"

engine = create_engine(
    DATABASE_URL, connect_args={"check_same_thread": False}
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True, nullable=False)
    password = Column(String, nullable=False)  # для простоты — без хеша
    full_name = Column(String, nullable=True)
    role = Column(String, nullable=True)  # директор, бухгалтер, пекарь и т.д.


def init_db():
    Base.metadata.create_all(bind=engine)
    # создаём дефолтного админа, если его нет
    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.username == "admin").first()
        if not admin:
            admin = User(
                username="admin",
                password="admin123",
                full_name="Администратор",
                role="admin",
            )
            db.add(admin)
            db.commit()
    finally:
        db.close()


@app.on_event("startup")
def on_startup():
    init_db()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def create_doc_from_template(template_id: str, title: str, replacements: Dict[str, str]) -> str:
    """
    1) Делаем копию файла-шаблона в нужной папке
    2) Внутри Google Docs заменяем {{PLACEHOLDER}} на значения
    3) Возвращаем ID созданного документа в Google Drive
    """
    # 1. копия шаблона
    body = {
        "name": title,
    }
    if DRIVE_TARGET_FOLDER_ID:
        body["parents"] = [DRIVE_TARGET_FOLDER_ID]

    copied_file = drive_service.files().copy(
        fileId=template_id,
        body=body
    ).execute()

    new_file_id = copied_file["id"]

    # 2. заменяем переменные в Google Docs
    requests_body = []
    for placeholder, value in replacements.items():
        # в шаблоне должны быть такие же плейсхолдеры, например: {{FULL_NAME}}
        requests_body.append({
            "replaceAllText": {
                "containsText": {
                    "text": f"{{{{{placeholder}}}}}",  # {{FULL_NAME}}
                    "matchCase": True
                },
                "replaceText": value
            }
        })

    docs_service.documents().batchUpdate(
        documentId=new_file_id,
        body={"requests": requests_body}
    ).execute()

    return new_file_id


def export_doc_as_pdf(file_id: str) -> bytes:
    """Экспорт документа из Google Docs в PDF (байты)."""
    pdf = drive_service.files().export(
        fileId=file_id,
        mimeType="application/pdf"
    ).execute()
    return pdf


# ---------------- "БАЗА" ДОКУМЕНТОВ ----------------


DOCUMENTS: Dict[str, Dict[str, Any]] = {}  # doc_id -> dict


# Настройки Telegram (задашь на Render как ENV)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")  # id человека, которому шлём уведомление


def send_telegram_message(text: str):
    """Отправка простого уведомления в Telegram."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID не настроены, уведомление не отправлено")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        requests.get(url, params={"chat_id": TELEGRAM_CHAT_ID, "text": text})
    except Exception as e:
        print("Ошибка отправки в Telegram:", e)


# ---------------- АВТОРИЗАЦИЯ / РЕГИСТРАЦИЯ ----------------

@app.get("/", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse("login.html", {"request": request, "error": None})


@app.post("/login", response_class=HTMLResponse)
async def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.username == username).first()
    if user and user.password == password:
        # На деле тут должна быть сессия/JWT,
        # но для демо — просто редирект
        response = RedirectResponse(url="/main", status_code=302)
        return response
    else:
        return templates.TemplateResponse(
            "login.html",
            {"request": request, "error": "Неверный логин или пароль"},
        )


@app.get("/register", response_class=HTMLResponse)
async def register_page(request: Request):
    return templates.TemplateResponse(
        "register.html",
        {"request": request, "error": None},
    )


@app.post("/register", response_class=HTMLResponse)
async def register(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    full_name: str = Form(""),
    role: str = Form("user"),
    db: Session = Depends(get_db),
):
    existing = db.query(User).filter(User.username == username).first()
    if existing:
        return templates.TemplateResponse(
            "register.html",
            {"request": request, "error": "Пользователь с таким логином уже существует"},
        )

    user = User(
        username=username,
        password=password,
        full_name=full_name,
        role=role,
    )
    db.add(user)
    db.commit()

    # после регистрации — на страницу логина
    return RedirectResponse(url="/", status_code=302)


# ---------------- ГЛАВНАЯ И ДОКУМЕНТЫ ----------------
# ---------- Специализированные документы ----------



@app.get("/document/leave/new", response_class=HTMLResponse)
async def new_leave_document_page(request: Request):
    return templates.TemplateResponse(
        "leave_request_new.html",
        {"request": request},
    )


@app.post("/document/leave/new", response_class=HTMLResponse)
async def create_leave_document(
    request: Request,
    full_name: str = Form(...),
    position: str = Form(...),
    department: str = Form(""),
    leave_type: str = Form(...),
    start_date: str = Form(...),
    end_date: str = Form(...),
    reason: str = Form(""),
    approver_name: str = Form(...),
):
    doc_id = str(uuid.uuid4())
    title = f"Заявление на отпуск ({full_name})"
    DOCUMENTS[doc_id] = {
        "id": doc_id,
        "title": title,
        "doc_type": "Заявление на отпуск",
        "signer_name": approver_name,
        "signature_type": "simple",
        "status": "Черновик",
        "kind": "leave",
        "fields": {
            "ФИО сотрудника": full_name,
            "Должность": position,
            "Подразделение": department,
            "Тип отпуска": leave_type,
            "Дата начала отпуска": start_date,
            "Дата окончания отпуска": end_date,
            "Причина": reason,
        },
    }
    return RedirectResponse(url=f"/document/{doc_id}", status_code=status.HTTP_302_FOUND)


@app.get("/document/hire/new", response_class=HTMLResponse)
async def new_hire_document_page(request: Request):
    return templates.TemplateResponse(
        "hire_request_new.html",
        {"request": request},
    )


@app.post("/document/hire/new", response_class=HTMLResponse)
async def create_hire_document(
    request: Request,
    full_name: str = Form(...),
    desired_position: str = Form(...),
    phone: str = Form(...),
    address: str = Form(""),
    start_date: str = Form(...),
    salary_expectation: str = Form(""),
    approver_name: str = Form(...),
):
    doc_id = str(uuid.uuid4())
    title = f"Заявление на приём ({full_name})"
    DOCUMENTS[doc_id] = {
        "id": doc_id,
        "title": title,
        "doc_type": "Заявление на приём на работу",
        "signer_name": approver_name,
        "signature_type": "simple",
        "status": "Черновик",
        "kind": "hire",
        "fields": {
            "ФИО": full_name,
            "Желаемая должность": desired_position,
            "Телефон": phone,
            "Адрес": address,
            "Дата начала работы": start_date,
            "Желаемая зарплата": salary_expectation,
        },
    }
    return RedirectResponse(url=f"/document/{doc_id}", status_code=status.HTTP_302_FOUND)


@app.get("/document/consent/new", response_class=HTMLResponse)
async def new_consent_document_page(request: Request):
    return templates.TemplateResponse(
        "consent_new.html",
        {"request": request},
    )


@app.post("/document/consent/new", response_class=HTMLResponse)
async def create_consent_document(
    request: Request,
    full_name: str = Form(...),
    passport_data: str = Form(...),
    address: str = Form(...),
    employer_name: str = Form(...),
    doc_date: str = Form(...),
):
    doc_id = str(uuid.uuid4())
    title = f"Согласие на обработку ПД ({full_name})"
    DOCUMENTS[doc_id] = {
        "id": doc_id,
        "title": title,
        "doc_type": "Согласие на обработку персональных данных",
        "signer_name": employer_name,
        "signature_type": "simple",
        "status": "Черновик",
        "kind": "consent",
        "fields": {
            "ФИО": full_name,
            "Паспортные данные": passport_data,
            "Адрес": address,
            "Работодатель": employer_name,
            "Дата документа": doc_date,
        },
    }
    return RedirectResponse(url=f"/document/{doc_id}", status_code=status.HTTP_302_FOUND)


@app.get("/main", response_class=HTMLResponse)
async def main_page(request: Request):
    # Для простоты не проверяем авторизацию
    return templates.TemplateResponse(
        "main.html",
        {"request": request, "documents": DOCUMENTS},
    )


@app.get("/document/new", response_class=HTMLResponse)
async def new_document_page(request: Request):
    return templates.TemplateResponse(
        "new_document.html",
        {"request": request},
    )


@app.post("/document/new", response_class=HTMLResponse)
async def create_document(
    request: Request,
    title: str = Form(...),
    doc_type: str = Form(...),
    signer_name: str = Form(...),
    signature_type: str = Form(...),  # simple / ecp_one / ecp_two
):
    doc_id = str(uuid.uuid4())
    DOCUMENTS[doc_id] = {
        "id": doc_id,
        "title": title,
        "doc_type": doc_type,
        "signer_name": signer_name,
        "signature_type": signature_type,
        "status": "Черновик",
    }
    return RedirectResponse(url=f"/document/{doc_id}", status_code=302)


@app.get("/document/{doc_id}/pdf")
async def generate_pdf(doc_id: str):
    doc = DOCUMENTS.get(doc_id)
    if not doc:
        return HTMLResponse("Документ не найден", status_code=404)

    filename = f"{doc_id}.pdf"
    filepath = os.path.join("static", filename)

    c = canvas.Canvas(filepath, pagesize=A4)
    width, height = A4

    kind = doc.get("kind")

    c.setFont("Helvetica-Bold", 16)
    c.drawString(50, height - 80, doc.get("doc_type", "Документ"))
    c.setFont("Helvetica", 12)

    y = height - 120

    if kind == "leave":
        fields = doc.get("fields", {})
        text_lines = [
            f"Заявление от: {fields.get('ФИО сотрудника', '')}",
            "",
            f"Прошу предоставить {fields.get('Тип отпуска', '').lower()}",
            f"с {fields.get('Дата начала отпуска', '')} по {fields.get('Дата окончания отпуска', '')}.",
            "",
            f"Должность: {fields.get('Должность', '')}",
            f"Подразделение: {fields.get('Подразделение', '')}",
            f"Причина: {fields.get('Причина', '')}",
        ]
    elif kind == "hire":
        fields = doc.get("fields", {})
        text_lines = [
            f"Заявление от: {fields.get('ФИО', '')}",
            "",
            f"Прошу принять меня на должность: {fields.get('Желаемая должность', '')}",
            f"Дата начала работы: {fields.get('Дата начала работы', '')}",
            "",
            f"Телефон: {fields.get('Телефон', '')}",
            f"Адрес: {fields.get('Адрес', '')}",
            f"Желаемый размер оплаты труда: {fields.get('Желаемая зарплата', '')}",
        ]
    elif kind == "consent":
        fields = doc.get("fields", {})
        text_lines = [
            f"Я, {fields.get('ФИО', '')},",
            f"паспорт: {fields.get('Паспортные данные', '')},",
            f"адрес: {fields.get('Адрес', '')},",
            "",
            f"даю своё согласие работодателю {fields.get('Работодатель', '')}",
            "на обработку моих персональных данных в соответствии с действующим законодательством.",
            "",
            f"Дата: {fields.get('Дата документа', '')}",
        ]
    else:
        # общий вариант
        text_lines = [
            f"Название: {doc.get('title', '')}",
            f"Тип документа: {doc.get('doc_type', '')}",
            f"Подписант: {doc.get('signer_name', '')}",
            f"Тип подписи: {doc.get('signature_type', '')}",
            f"Статус: {doc.get('status', '')}",
        ]

    for line in text_lines:
        c.drawString(50, y, line)
        y -= 20

    c.showPage()
    c.save()

    return FileResponse(filepath, media_type="application/pdf", filename=filename)



@app.get("/document/{doc_id}/pdf")
async def generate_pdf(doc_id: str):
    doc = DOCUMENTS.get(doc_id)
    if not doc:
        return HTMLResponse("Документ не найден", status_code=404)

    # Генерация простого PDF
    filename = f"{doc_id}.pdf"
    filepath = os.path.join("static", filename)

    c = canvas.Canvas(filepath, pagesize=A4)
    width, height = A4

    c.setFont("Helvetica-Bold", 16)
    c.drawString(50, height - 80, f"Документ: {doc['title']}")

    c.setFont("Helvetica", 12)
    c.drawString(50, height - 120, f"Тип документа: {doc['doc_type']}")
    c.drawString(50, height - 140, f"Подписант: {doc['signer_name']}")
    c.drawString(50, height - 160, f"Тип подписи: {doc['signature_type']}")
    c.drawString(50, height - 190, f"Статус: {doc['status']}")

    c.showPage()
    c.save()

    return FileResponse(filepath, media_type="application/pdf", filename=filename)


@app.post("/document/{doc_id}/send")
async def send_document_for_signature(doc_id: str):
    doc = DOCUMENTS.get(doc_id)
    if not doc:
        return HTMLResponse("Документ не найден", status_code=404)

    doc["status"] = "Отправлен на подпись"
    # Уведомление в Telegram
    text = f"Новый документ на подпись:\nНазвание: {doc['title']}\nТип: {doc['doc_type']}\nПодписант: {doc['signer_name']}"
    send_telegram_message(text)
    # Простой ответ (на фронте можно дернуть fetch и обновить страницу)
    return {"ok": True, "status": doc["status"]}

# Запуск локально:
# uvicorn main:app --reload
