import json
import math
import os
import queue
import random
import subprocess
import tempfile
import threading
import tkinter as tk
import traceback
import wave
import webbrowser
import winsound
from datetime import datetime
from urllib.parse import quote_plus

# =====================================================================
#  SETTINGS
# =====================================================================
AI_NAME = "BiBi"
DOTTED_TITLE = False  # True would show B.I.B.I
WAKE_PHRASE = "HEY JARVIS"  # what you actually say (the wake model is fixed)
# =====================================================================

AI_TITLE = ".".join(AI_NAME.upper()) if DOTTED_TITLE else AI_NAME.upper()

OLLAMA_MODEL = "llama3.1:8b"
BASE_SYSTEM = (
    f"You are {AI_NAME}, a witty, concise personal assistant. Your name is "
    f"{AI_NAME}. Keep replies to one or two short sentences. Use a tool only "
    "when the user asks for an action (open something, search, set a timer, "
    "remember or forget something) or asks for the current time or date. When "
    "the user asks you to remember something, call the remember tool. When "
    "asked to forget something, call the forget tool. For normal conversation, "
    "just answer without tools."
)
SAMPLE_RATE = 16000
RECORD_SECONDS = 5
WAKE_THRESHOLD = 0.5  # lower = easier to trigger, higher = fewer false triggers
MAX_FACTS = 100
MAX_HISTORY = 40

HERE = os.path.dirname(os.path.abspath(__file__))
MEMORY_FILE = os.path.join(HERE, "memory.json")
VOICE_PATH = os.path.join(HERE, "en_GB-alan-medium.onnx")

# Messages from the assistant thread to the window: (kind, text)
ui_queue = queue.Queue()
stop_event = threading.Event()
manual_trigger = threading.Event()


def ui(kind, text=""):
    ui_queue.put((kind, text))


# ---------------- MEMORY ----------------


def load_memory():
    try:
        with open(MEMORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return list(data.get("facts", [])), list(data.get("history", []))
    except Exception:
        return [], []


def save_memory():
    data = {"facts": facts[-MAX_FACTS:], "history": history[-MAX_HISTORY:]}
    tmp = MEMORY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, MEMORY_FILE)


facts, history = load_memory()

# ---------------- MODELS (loaded in the background thread) ----------------
stt = None
oww = None
piper_voice = None
fallback_engine = None


def load_models():
    global stt, oww, piper_voice
    ui("status", "Loading")
    ui("log", f"Memory: {len(facts)} facts, {len(history)} past messages.")

    if os.path.exists(VOICE_PATH):
        try:
            from piper import PiperVoice

            piper_voice = PiperVoice.load(VOICE_PATH)
            ui("log", "Piper voice loaded.")
        except Exception as e:
            ui("log", f"Piper failed, using basic voice: {e}")
    else:
        ui("log", "Piper voice file not found, using basic voice.")

    ui("log", "Loading speech model...")
    from faster_whisper import WhisperModel

    stt = WhisperModel("base.en", device="cpu", compute_type="int8")

    ui("log", "Loading wake word model...")
    import openwakeword
    from openwakeword.model import Model

    try:
        oww = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
    except Exception:
        ui("log", "Downloading wake word models (one time)...")
        openwakeword.utils.download_models()
        oww = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")


def speak(text):
    global fallback_engine
    text = text.replace("*", "").replace("#", "")
    if piper_voice is not None:
        try:
            path = os.path.join(tempfile.gettempdir(), "assistant_tts.wav")
            with wave.open(path, "wb") as wf:
                piper_voice.synthesize_wav(text, wf)
            winsound.PlaySound(path, winsound.SND_FILENAME)
            return
        except Exception as e:
            ui("log", f"Piper error, using basic voice: {e}")
    if fallback_engine is None:
        import pyttsx3

        fallback_engine = pyttsx3.init()
    fallback_engine.say(text)
    fallback_engine.runAndWait()


# ---------------- TOOLS ----------------
# Only apps listed here can be opened (safer than running any command).
APPS = {
    "notepad": "notepad",
    "calculator": "calc",
    "chrome": "chrome",
    "spotify": "spotify",
    "vscode": "code",
    "paint": "mspaint",
    "file explorer": "explorer",
    "settings": "ms-settings:",
}


def get_time() -> str:
    """Get the current date and time."""
    return datetime.now().strftime("%A, %d %B %Y, %I:%M %p")


def open_app(name: str) -> str:
    """Open an application on the computer.

    Args:
        name: App to open. One of: notepad, calculator, chrome, spotify, vscode, paint, file explorer, settings.
    """
    key = name.lower().strip()
    if key not in APPS:
        return f"I can't open '{name}'. I can open: {', '.join(APPS)}."
    subprocess.Popen(["cmd", "/c", "start", "", APPS[key]])
    return f"Opened {key}."


def open_website(url: str) -> str:
    """Open a website in the default browser.

    Args:
        url: Website address, for example youtube.com or https://github.com
    """
    url = url.strip()
    if "." not in url:
        return "That doesn't look like a website address."
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    webbrowser.open(url)
    return f"Opened {url}."


def search_web(query: str) -> str:
    """Search Google for something and show the results in the browser.

    Args:
        query: What to search for.
    """
    webbrowser.open("https://www.google.com/search?q=" + quote_plus(query))
    return f"Opened Google results for '{query}'."


def set_timer(seconds: int, label: str = "Timer") -> str:
    """Set a countdown timer that beeps when it finishes.

    Args:
        seconds: Length of the timer in seconds (convert minutes to seconds).
        label: Short name for the timer.
    """

    def done():
        ui("log", f"*** {label} finished! ***")
        for _ in range(3):
            winsound.Beep(1000, 500)

    t = threading.Timer(int(seconds), done)
    t.daemon = True
    t.start()
    return f"{label} set for {int(seconds)} seconds."


def remember(fact: str) -> str:
    """Save a fact about the user or their preferences to long-term memory.

    Args:
        fact: The fact to remember, written as a short sentence, for example "The user's name is Sam".
    """
    fact = fact.strip()
    if not fact:
        return "Nothing to remember."
    if fact.lower() in (f.lower() for f in facts):
        return "I already know that."
    facts.append(fact)
    save_memory()
    return f"Remembered: {fact}"


def forget(keyword: str) -> str:
    """Delete saved facts that contain a keyword.

    Args:
        keyword: A word or phrase that appears in the fact(s) to delete.
    """
    global facts
    key = keyword.lower().strip()
    if not key:
        return "Tell me what to forget."
    kept = [f for f in facts if key not in f.lower()]
    removed = len(facts) - len(kept)
    facts = kept
    save_memory()
    return f"Forgot {removed} item(s)." if removed else "I had nothing like that saved."


TOOLS = [get_time, open_app, open_website, search_web, set_timer, remember, forget]
TOOL_MAP = {f.__name__: f for f in TOOLS}

# ---------------- LISTENING ----------------


def wait_for_wake_word():
    """Returns True when woken (by voice or the button), False if stopping."""
    import sounddevice as sd

    if hasattr(oww, "reset"):
        oww.reset()
    manual_trigger.clear()
    with sd.InputStream(
        samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=1280
    ) as stream:
        while not stop_event.is_set():
            data, _ = stream.read(1280)
            if manual_trigger.is_set():
                manual_trigger.clear()
                return True
            scores = oww.predict(data.flatten())
            if max(scores.values()) > WAKE_THRESHOLD:
                return True
    return False


def listen():
    import sounddevice as sd

    audio = sd.rec(
        int(RECORD_SECONDS * SAMPLE_RATE),
        samplerate=SAMPLE_RATE,
        channels=1,
        dtype="float32",
    )
    sd.wait()
    segments, _ = stt.transcribe(
        audio.flatten(), language="en", beam_size=1, temperature=0.0, vad_filter=True
    )
    return " ".join(s.text for s in segments).strip()


# ---------------- BRAIN ----------------


def build_system():
    if not facts:
        return BASE_SYSTEM
    known = "\n".join(f"- {f}" for f in facts)
    return BASE_SYSTEM + "\n\nThings you know about the user:\n" + known


def ask(user_text):
    import ollama

    messages = (
        [{"role": "system", "content": build_system()}]
        + history[-20:]
        + [{"role": "user", "content": user_text}]
    )
    reply = "Sorry, I got stuck."
    for _ in range(4):
        r = ollama.chat(model=OLLAMA_MODEL, messages=messages, tools=TOOLS)
        msg = r.message
        if not msg.tool_calls:
            reply = msg.content or "Done."
            break
        messages.append(msg)
        for call in msg.tool_calls:
            fn = TOOL_MAP.get(call.function.name)
            try:
                result = fn(**call.function.arguments) if fn else "Unknown tool."
            except Exception as e:
                result = f"Error: {e}"
            ui("log", f"[tool] {call.function.name} -> {result}")
            messages.append(
                {"role": "tool", "content": str(result), "tool_name": call.function.name}
            )

    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": reply})
    save_memory()
    return reply


# ---------------- ASSISTANT THREAD ----------------


def assistant_loop():
    try:
        load_models()
        ui("status", "Waiting")
        while not stop_event.is_set():
            if not wait_for_wake_word():
                break
            winsound.Beep(900, 150)  # short beep = I'm listening
            ui("status", "Listening")
            text = listen()
            if text.lower().strip(" .!?") in ("quit", "exit", "goodbye", "bye"):
                ui("status", "Speaking")
                speak("Goodbye.")
                ui("quit")
                break
            if not text:
                ui("log", "I didn't catch that.")
                ui("status", "Waiting")
                continue
            ui("you", text)
            ui("status", "Thinking")
            reply = ask(text)
            ui("assistant", reply)
            ui("status", "Speaking")
            speak(reply)
            ui("status", "Waiting")
    except Exception as e:
        traceback.print_exc()
        ui("log", f"ERROR: {e}")
        ui("status", "Error")


# ---------------- SCI-FI HUD WINDOW ----------------
BG = "#050a14"
PANEL_BG = "#08121f"
EDGE = "#0e4b5a"
FONT = "Consolas"

# color (rgb), ring speed, core pulse rate, label
STATES = {
    "Loading": ((255, 213, 79), 2.5, 1.0, "INITIALIZING"),
    "Waiting": ((0, 229, 255), 0.8, 0.5, "STANDING BY"),
    "Listening": ((0, 255, 157), 1.6, 2.2, "LISTENING"),
    "Thinking": ((255, 171, 64), 4.5, 3.0, "PROCESSING"),
    "Speaking": ((213, 128, 255), 1.8, 5.0, "RESPONDING"),
    "Error": ((255, 82, 82), 0.3, 1.5, "SYSTEM FAULT"),
}


def hex_of(rgb):
    return "#%02x%02x%02x" % tuple(max(0, min(255, int(v))) for v in rgb)


def rgb_of(h):
    h = h.lstrip("#")
    return tuple(int(h[i : i + 2], 16) for i in (0, 2, 4))


def blend(rgb, other, amount):
    """amount 0 = rgb, 1 = other."""
    return tuple(a + (b - a) * amount for a, b in zip(rgb, other))


def circ(cx, cy, r):
    return (cx - r, cy - r, cx + r, cy + r)


class AssistantWindow:
    W, H = 440, 300
    CX, CY = 220, 146

    def __init__(self, root):
        self.root = root
        root.title(AI_TITLE)
        root.geometry("440x720")
        root.minsize(440, 720)
        root.configure(bg=BG)
        root.attributes("-topmost", True)
        try:
            root.attributes("-alpha", 0.96)
        except tk.TclError:
            pass
        root.protocol("WM_DELETE_WINDOW", self.close)

        self.bg_rgb = rgb_of(BG)
        self.state = "Loading"
        self.cur = list(STATES["Loading"][0])
        self.speed = STATES["Loading"][1]
        self.angle = 0.0
        self.t = 0.0
        self.type_job = None

        self.canvas = tk.Canvas(
            root, width=self.W, height=self.H, bg=BG, highlightthickness=0
        )
        self.canvas.pack(pady=(6, 0))
        self.build_hud()

        self.you_box = self.make_panel("> USER INPUT", 2)
        self.ai_box = self.make_panel(f"> {AI_NAME.upper()} RESPONSE", 4)

        self.make_label("> SYSTEM LOG")
        self.log = tk.Text(
            root, height=7, font=(FONT, 8), bg=BG, fg="#5f8fa8",
            relief="flat", wrap="word", state="disabled",
            highlightthickness=1, highlightbackground=EDGE, highlightcolor=EDGE,
        )
        self.log.pack(fill="x", padx=16, pady=(0, 8))

        buttons = tk.Frame(root, bg=BG)
        buttons.pack(pady=(2, 12))
        self.make_button(buttons, "[ ACTIVATE ]", manual_trigger.set)
        self.make_button(buttons, "[ SHUT DOWN ]", self.close)

        self.animate()
        self.tick_clock()
        self.poll()

    # ---- building blocks ----
    def make_label(self, text):
        tk.Label(
            self.root, text=text, font=(FONT, 8, "bold"), fg="#00b8d4",
            bg=BG, anchor="w",
        ).pack(fill="x", padx=16, pady=(6, 1))

    def make_panel(self, title, lines):
        self.make_label(title)
        frame = tk.Frame(
            self.root, bg=PANEL_BG, highlightthickness=1,
            highlightbackground=EDGE, highlightcolor=EDGE,
        )
        frame.pack(fill="x", padx=16)
        label = tk.Label(
            frame, text="", font=(FONT, 11), fg="#d8f6ff", bg=PANEL_BG,
            anchor="nw", justify="left", wraplength=388, height=lines,
        )
        label.pack(fill="x", padx=8, pady=6)
        return label

    def make_button(self, parent, text, command):
        b = tk.Button(
            parent, text=text, command=command, font=(FONT, 10, "bold"),
            fg="#00e5ff", bg=BG, activebackground="#06303a",
            activeforeground="#7df3ff", relief="flat", cursor="hand2",
            highlightthickness=1, highlightbackground="#00b8d4", width=14, pady=4,
        )
        b.pack(side="left", padx=8)
        b.bind("<Enter>", lambda e: b.configure(bg="#06303a"))
        b.bind("<Leave>", lambda e: b.configure(bg=BG))
        return b

    def build_hud(self):
        c, cx, cy, W, H = self.canvas, self.CX, self.CY, self.W, self.H

        # static faint rings
        self.static = [
            (c.create_oval(circ(cx, cy, r), width=1), r) for r in (130, 104, 56)
        ]
        # outer rotating arcs (glow underneath + bright on top)
        self.outer_glow = [
            c.create_arc(circ(cx, cy, 116), start=i * 120, extent=70,
                         style="arc", width=9) for i in range(3)
        ]
        self.outer = [
            c.create_arc(circ(cx, cy, 116), start=i * 120, extent=70,
                         style="arc", width=2) for i in range(3)
        ]
        # middle dashed ring
        self.mid = [
            c.create_arc(circ(cx, cy, 94), start=i * 30, extent=16,
                         style="arc", width=3) for i in range(12)
        ]
        # tick ring
        self.ticks = [c.create_line(0, 0, 0, 0, width=1) for _ in range(60)]
        # core glow + core
        self.core_glow = [c.create_oval(0, 0, 0, 0, width=2) for _ in range(3)]
        self.core = c.create_oval(0, 0, 0, 0, width=2)
        self.core_dot = c.create_oval(0, 0, 0, 0, width=0)

        # scanline
        self.scan = c.create_line(0, 0, W, 0)

        # corner brackets
        self.corners = []
        s, m = 22, 6
        for x, y, dx, dy in ((m, m, 1, 1), (W - m, m, -1, 1),
                             (m, H - m, 1, -1), (W - m, H - m, -1, -1)):
            self.corners.append(
                c.create_line(x + dx * s, y, x, y, x, y + dy * s, width=2)
            )

        # texts
        self.title = c.create_text(
            16, 14, text=AI_TITLE, anchor="nw", font=(FONT, 13, "bold")
        )
        self.subtitle = c.create_text(
            16, 34, text=f"SAY '{WAKE_PHRASE.upper()}'", anchor="nw", font=(FONT, 8)
        )
        self.clock = c.create_text(
            W - 16, 14, text="", anchor="ne", font=(FONT, 13, "bold")
        )
        self.date = c.create_text(W - 16, 34, text="", anchor="ne", font=(FONT, 8))
        self.status_text = c.create_text(
            cx, H - 16, text="INITIALIZING", font=(FONT, 15, "bold")
        )

    # ---- animation ----
    def set_state(self, name):
        if name in STATES:
            self.state = name

    def animate(self):
        c, cx, cy = self.canvas, self.CX, self.CY
        self.t += 0.033
        target, speed, pulse_rate, label = STATES[self.state]

        # smooth transitions
        for i in range(3):
            self.cur[i] += (target[i] - self.cur[i]) * 0.12
        self.speed += (speed - self.speed) * 0.08
        self.angle = (self.angle + self.speed * 1.2) % 3600

        col = hex_of(self.cur)
        mid_col = hex_of(blend(self.cur, self.bg_rgb, 0.35))
        dim = hex_of(blend(self.cur, self.bg_rgb, 0.72))
        faint = hex_of(blend(self.cur, self.bg_rgb, 0.88))

        for item, _ in self.static:
            c.itemconfigure(item, outline=faint)

        for i, (g, a) in enumerate(zip(self.outer_glow, self.outer)):
            start = (-self.angle + i * 120) % 360
            c.itemconfigure(g, start=start, outline=faint)
            c.itemconfigure(a, start=start, outline=col)

        for i, seg in enumerate(self.mid):
            start = (self.angle * 1.6 + i * 30) % 360
            c.itemconfigure(seg, start=start, outline=mid_col)

        # tick ring
        base = -self.angle * 0.5
        for k, tick in enumerate(self.ticks):
            a = math.radians(base + k * 6)
            long = k % 5 == 0
            r1, r2 = 66, (80 if long else 74)
            c.coords(
                tick,
                cx + r1 * math.cos(a), cy - r1 * math.sin(a),
                cx + r2 * math.cos(a), cy - r2 * math.sin(a),
            )
            c.itemconfigure(tick, fill=mid_col if long else dim)

        # pulsing core
        pulse = 0.5 + 0.5 * math.sin(self.t * pulse_rate * math.tau)
        if self.state == "Speaking":
            pulse = min(1.0, pulse * 0.6 + random.random() * 0.5)
        r = 24 + 9 * pulse
        for i, g in enumerate(self.core_glow):
            gr = r + 7 * (i + 1)
            c.coords(g, circ(cx, cy, gr))
            c.itemconfigure(g, outline=hex_of(blend(self.cur, self.bg_rgb, 0.55 + 0.15 * i)))
        c.coords(self.core, circ(cx, cy, r))
        c.itemconfigure(
            self.core, outline=col, fill=hex_of(blend(self.cur, self.bg_rgb, 0.7))
        )
        c.coords(self.core_dot, circ(cx, cy, r * 0.45))
        c.itemconfigure(self.core_dot, fill=col)

        # scanline sweeping down
        y = (self.t * 70) % self.H
        c.coords(self.scan, 0, y, self.W, y)
        c.itemconfigure(self.scan, fill=faint)

        for corner in self.corners:
            c.itemconfigure(corner, fill=mid_col)
        c.itemconfigure(self.title, fill=col)
        c.itemconfigure(self.subtitle, fill=dim)
        c.itemconfigure(self.clock, fill=col)
        c.itemconfigure(self.date, fill=dim)
        c.itemconfigure(self.status_text, text=label, fill=col)

        self.root.after(33, self.animate)

    def tick_clock(self):
        now = datetime.now()
        self.canvas.itemconfigure(self.clock, text=now.strftime("%H:%M:%S"))
        self.canvas.itemconfigure(self.date, text=now.strftime("%a %d %b %Y").upper())
        self.root.after(1000, self.tick_clock)

    # ---- text helpers ----
    def type_text(self, label, text, i=0):
        if i == 0 and self.type_job is not None:
            self.root.after_cancel(self.type_job)
        label.configure(text=text[:i])
        if i < len(text):
            self.type_job = self.root.after(
                18, lambda: self.type_text(label, text, i + 1)
            )
        else:
            self.type_job = None

    def add_log(self, text):
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log.configure(state="normal")
        self.log.insert("end", f"{stamp}  {text}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    # ---- messages from the assistant thread ----
    def poll(self):
        try:
            while True:
                kind, text = ui_queue.get_nowait()
                if kind == "status":
                    self.set_state(text)
                elif kind == "you":
                    self.you_box.configure(text=text)
                    self.add_log(f"YOU: {text}")
                elif kind == "assistant":
                    self.type_text(self.ai_box, text)
                    self.add_log(f"{AI_NAME.upper()}: {text}")
                elif kind == "log":
                    self.add_log(text)
                elif kind == "quit":
                    self.close()
                    return
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def close(self):
        stop_event.set()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    AssistantWindow(root)
    threading.Thread(target=assistant_loop, daemon=True).start()
    root.mainloop()