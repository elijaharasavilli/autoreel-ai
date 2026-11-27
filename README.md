# AutoReel AI

Turn long videos into script-aware short clips, then publish to Instagram and track analytics.
Runs fully locally and free: Python, FFmpeg, faster-whisper and Ollama.

## Status
- [x] Phase 1: project setup, config, database, logging, environment check
- [x] Phase 2: video ingest, FFprobe validation, audio extraction
- [x] Phase 3: transcription (faster-whisper) with resume, cache, SRT/VTT/TXT/JSON
- [x] Phase 4: script-aware clip planning (3 modes, explainable scores, local LLM titles)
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

## Usage
```powershell
python -m autoreel.cli probe "E:\Videos\talk.mp4"           # check a video
python -m autoreel.cli ingest "E:\Videos\talk.mp4" --mode hybrid
python -m autoreel.cli list                                  # see videos and jobs
python -m autoreel.cli extract-audio <video_id>              # 16 kHz mono WAV
python -m autoreel.cli transcribe <video_id>                 # speech to text
python -m autoreel.cli transcript <video_id>                 # show sentences
python -m autoreel.cli plan <video_id> --mode hybrid         # plan clips
python -m autoreel.cli clips <video_id> --details            # review the plan
python -m autoreel.cli clip-status <clip_id> approved        # approve / reject
```
Modes: `sequential` (story parts), `highlights` (best moments), `hybrid` (both).

## Project structure
```
autoreel/
  config.py         settings from .env
  database.py       SQLite engine and sessions
  models.py         Video and Job tables
  logging_setup.py  console + file logging
  doctor.py         environment check
  cli.py            command line interface
  ingest.py         validate, copy and register videos
  media/            FFprobe metadata and audio extraction
  transcription/    faster-whisper engine, sentences, exports
  jobs.py           job status updates
  planning/         topic boundaries, Mode A/B/C clip selection, scoring
  llm/              local Ollama client (titles, embeddings)
tests/              pytest tests
data/               videos, database, logs (not committed)
```
