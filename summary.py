"""Meeting summary with a local AI (Ollama). Everything stays on this PC.

Long meetings are read in parts: notes for each part first, then one final summary
made from the notes, so a one-hour call fits a small local model.
"""
import json
import os
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

from engine import log

# Requests only ever go to the local Ollama server, never through a proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

PART_WORDS = 1300          # words read per part
NOTES_WORDS = 3000         # notes longer than this are condensed before the final summary

SYSTEM = ("You are a careful meeting note-taker. The text is an automatic speech-recognition transcript: "
          "it may contain mistakes and has no speaker names. Use only what is in the text. "
          "Never invent names, dates, numbers or decisions. Keep tenses right: something that someone "
          "will do later is planned, not done. Name a person as responsible only when the text clearly says so. "
          "Write in the language of the transcript.")

NOTES_PROMPT = ("This is part {i} of {n} of a meeting transcript.\n"
                "Write short bullet notes (use '-'): topics discussed, decisions, action items "
                "(what, who, when, only if stated), numbers, names, dates and open questions. "
                "No introduction and no closing remarks.\n\nTranscript:\n{text}")

CONDENSE_PROMPT = ("These are bullet notes from consecutive parts of one meeting.\n"
                   "Merge them into shorter bullet notes (use '-'). Keep every decision, action item, "
                   "number, name and date. Remove repeats.\n\nNotes:\n{text}")

FINAL_FORMAT = ("Write the meeting summary in Markdown, in exactly this layout:\n"
                "## Overview\n2 to 3 sentences.\n"
                "## Key points\nBullets (use '-').\n"
                "## Decisions\nBullets, or 'None stated'.\n"
                "## Action items\nBullets: what, who, when (only what was said), or 'None stated'.\n"
                "## Open questions\nBullets, or 'None'.\n"
                "Merge duplicates. Keep it short and concrete.")

FINAL_FROM_NOTES = "These are notes from every part of one meeting, in order.\n" + FINAL_FORMAT + "\n\nNotes:\n{text}"
FINAL_FROM_TEXT = "This is the transcript of one meeting.\n" + FINAL_FORMAT + "\n\nTranscript:\n{text}"


class SummaryError(Exception):
    """A problem the user can act on; the message is shown as is."""


class Cancelled(Exception):
    pass


def _post(url, path, payload, timeout):
    request = urllib.request.Request(url.rstrip("/") + path, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
    with _OPENER.open(request, timeout=timeout) as reply:
        return json.loads(reply.read())


def _installed_models(url, timeout=3):
    with _OPENER.open(url.rstrip("/") + "/api/tags", timeout=timeout) as reply:
        return {m.get("name", "") for m in json.loads(reply.read()).get("models", [])}


def ollama_exe():
    found = shutil.which("ollama")
    if found:
        return found
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
    return str(local) if local.exists() else None


def ensure_ready(url, model, cancelled):
    """Start Ollama if it is installed but not running; check the model is there."""
    try:
        names = _installed_models(url)
    except Exception:
        exe = ollama_exe()
        if not exe:
            raise SummaryError("The local AI (Ollama) is not installed on this PC.\n"
                               "Install it from ollama.com, then run:  ollama pull " + model)
        subprocess.Popen([exe, "serve"], creationflags=subprocess.CREATE_NO_WINDOW,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        names = None
        for _ in range(40):                     # up to ~20 s for the server to come up
            if cancelled():
                raise Cancelled()
            time.sleep(0.5)
            try:
                names = _installed_models(url)
                break
            except Exception:
                continue
        if names is None:
            raise SummaryError("The local AI (Ollama) did not start. Open Ollama once from the Start menu, then try again.")
    wanted = model if ":" in model else model + ":latest"
    if wanted not in names:
        raise SummaryError(f'The local AI model "{model}" is not installed.\n'
                           f"Open a terminal and run:  ollama pull {model}")


def _chat(cfg, prompt, ctx, max_tokens):
    payload = {
        "model": cfg["summary_model"],
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
        "stream": False,
        "keep_alive": "3m",                      # frees the GPU soon after the summary
        "options": {"temperature": 0.2, "num_ctx": ctx, "num_predict": max_tokens},
    }
    try:
        return _post(cfg["ollama_url"], "/api/chat", payload, timeout=600)["message"]["content"].strip()
    except SummaryError:
        raise
    except Exception as e:
        log.exception("summary request failed")
        raise SummaryError(f"The local AI stopped answering ({e}).")


def _words(text):
    return len(text.split())


def split_parts(lines, size=None):
    size = size or PART_WORDS
    parts, current, count = [], [], 0
    for line in lines:
        w = _words(line)
        if current and count + w > size:
            parts.append("\n".join(current))
            current, count = [], 0
        current.append(line)
        count += w
    if current:
        parts.append("\n".join(current))
    return parts


def summarize(history, cfg, progress, cancelled):
    """history = [(datetime, text)]. Returns the summary as Markdown."""
    lines = [f"[{stamp:%H:%M}] {text}" for stamp, text in history]
    if sum(_words(line) for line in lines) < 40:
        raise SummaryError("There is not enough captioned text to summarize yet.")

    progress("Starting the local AI…")
    ensure_ready(cfg["ollama_url"], cfg["summary_model"], cancelled)

    parts = split_parts(lines)
    if len(parts) == 1:
        progress("Writing the summary…")
        return _chat(cfg, FINAL_FROM_TEXT.format(text=parts[0]), 4096, 700)

    notes = []
    for i, part in enumerate(parts, 1):
        if cancelled():
            raise Cancelled()
        progress(f"Reading part {i} of {len(parts)}…")
        notes.append(_chat(cfg, NOTES_PROMPT.format(i=i, n=len(parts), text=part), 4096, 600))

    while sum(_words(n) for n in notes) > NOTES_WORDS:       # a very long meeting: shrink the notes first
        if cancelled():
            raise Cancelled()
        progress("Condensing the notes…")
        groups, current, count = [], [], 0
        for note in notes:
            if current and count + _words(note) > NOTES_WORDS // 2:
                groups.append("\n".join(current))
                current, count = [], 0
            current.append(note)
            count += _words(note)
        groups.append("\n".join(current))
        if len(groups) >= len(notes):
            break
        notes = [_chat(cfg, CONDENSE_PROMPT.format(text=g), 8192, 600) for g in groups]

    if cancelled():
        raise Cancelled()
    progress("Writing the summary…")
    return _chat(cfg, FINAL_FROM_NOTES.format(text="\n\n".join(notes)), 8192, 800)
