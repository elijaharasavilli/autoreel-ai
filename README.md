# AutoReel AI

Turn long videos into script-aware short clips, then publish to Instagram and track analytics.
Runs fully locally and free: Python, FFmpeg, faster-whisper and Ollama.

## Status
- [x] Phase 1: project setup, config, database, logging, environment check
- [ ] Phase 2: video upload and validation (FFprobe)
- [ ] Phase 3: transcription (faster-whisper)
- [ ] Phase 4: smart clip planning
- [ ] Phase 5: rendering (9:16, subtitles)
- [ ] Phase 6: Streamlit dashboard

## Setup (Windows PowerShell)
```powershell
cd E:\Projects\autoreel-ai
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
python -m autoreel.doctor
pytest
```

## Project structure
```
autoreel/
  config.py         settings from .env
  database.py       SQLite engine and sessions
  models.py         Video and Job tables
  logging_setup.py  console + file logging
  doctor.py         environment check
tests/              pytest tests
data/               videos, database, logs (not committed)
```
