# AutoReel AI

Turn long videos into script-aware short clips, then publish to Instagram and track analytics.
Runs fully locally and free: Python, FFmpeg, faster-whisper and Ollama.

## Status
- [x] Phase 1: project setup, config, database, logging, environment check
- [x] Phase 2: video ingest, FFprobe validation, audio extraction
- [x] Phase 3: transcription (faster-whisper) with resume, cache, SRT/VTT/TXT/JSON
- [x] Phase 4: script-aware clip planning (3 modes, explainable scores, local LLM titles)
- [x] Phase 5: rendering (9:16 blur/crop/fit, word-highlight subtitles, hook overlay, loudness, quality checks)
- [x] Phase 6: Streamlit dashboard (add videos, background tasks, review/edit/approve clips, preview renders)
- [x] Phase 7: grounded Instagram captions, hashtag filtering, review flags, editable post text
- [x] Phase 8: scheduled Instagram publishing (queue, worker, retries, duplicate protection, temporary public link)
- [ ] Phase 9: analytics and recommendations

## Setup (Windows PowerShell)
```powershell
cd E:\Projects\autoreel-ai
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
python -m autoreel.doctor
pytest
```

## Dashboard
```powershell
python -m streamlit run autoreel/dashboard/app.py
```
Opens in your browser at http://localhost:8501.

## Command line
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
python -m autoreel.cli render <video_id>                     # render approved clips
python -m autoreel.cli render <video_id> --all --theme boxed # render every clip
python -m autoreel.cli process <video_id>                    # transcribe + plan
python -m autoreel.cli captions <video_id>                   # Instagram captions
python -m autoreel.cli post-text <clip_id>                   # final caption text
python -m autoreel.cli ig-connect                            # connect Instagram (see docs/INSTAGRAM_SETUP.md)
python -m autoreel.cli schedule <video_id>                   # queue ready clips
python -m autoreel.cli queue                                 # see the queue
python -m autoreel.cli worker                                # post on schedule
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
  render/           FFmpeg vertical rendering, ASS subtitles, output checks
  dashboard/        Streamlit app and background task runner
  captions/         grounded captions, hashtag checks, post text
  publish/          Instagram client, scheduler, worker, temporary public link
tests/              pytest tests
data/               videos, database, logs (not committed)
```
