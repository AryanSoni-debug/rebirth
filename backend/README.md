# RescueNet Backend

FastAPI + SQLite backend for RescueNet.

## Structure

- `main.py`: FastAPI application, static frontend serving, health check, auth, admin, and AI endpoints.
- `security.py`: SQLite user/session storage, `PBKDF2-SHA256` password hashing, HTTP-only cookie sessions, role checks, and rate limiting.
- `ai_verify.py`: Accident photo verification pipeline (Pillow forensics, EXIF/GPS distance check, `dhash` duplicate detection, optional Hugging Face & Claude Vision checks).
- `assistant.py`: First-aid guidance engine backed by `../data/firstaid.json` with optional LLM fallback.
- `clear_login_records.py`: Utility script to clear recorded login failure entries.

## Running

From the repository root:

```powershell
.\run.ps1
```

Or manually:

```powershell
uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000
```
