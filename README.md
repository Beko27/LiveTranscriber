# Live Transcriber

Floating live captions for whatever your PC plays (system audio, never the microphone).
Speech recognition runs locally with faster-whisper. Windows only.

## Setup

Needs [Git](https://git-scm.com) and [uv](https://docs.astral.sh/uv/). In PowerShell:

    git clone https://github.com/Beko27/LiveTranscriber.git
    cd LiveTranscriber
    uv venv --python 3.12 .venv
    uv pip install --python .venv\Scripts\python.exe -r requirements.txt

Then double-click `Run Dev.bat`. The speech model downloads the first time you press play.
An NVIDIA GPU is used if present, otherwise it runs on the CPU.

To build a standalone exe, run `build.bat` (output: `dist\LiveTranscriber\LiveTranscriber.exe`).

Meeting summaries are optional and need [Ollama](https://ollama.com): `ollama pull qwen2.5:7b`.
