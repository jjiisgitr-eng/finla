# arbdesk/execute.py
# Linguagem: Python 3.11+ | Plataforma: Windows (clipboard/type) + cross (ticket) | Deps: stdlib + ctypes
# Camada de execução. O Trade API não expõe endpoint de ordem — a execução acontece no cliente.
# Aqui: ticket pronto, clipboard e digitação no jogo por tecla manual (uma ação por pressionada),
# que é o formato que as regras de macro da GGG permitem: invocação manual, função única, uma ação.
from __future__ import annotations

import logging
import platform
import shutil
import subprocess
import time
from dataclasses import dataclass

from .profit import Opportunity

log = logging.getLogger("arbdesk.execute")

VK_RETURN = 0x0D
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1


@dataclass
class Ticket:
    route: str
    text: str
    whispers: list[str]


def build_ticket(opp: Opportunity) -> Ticket:
    text = opp.ticket or _fallback_ticket(opp)
    whispers = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("whisper"):
            whispers.append(stripped.split(":", 1)[1].strip() if ":" in stripped else stripped)
    return Ticket(route=opp.route, text=text, whispers=whispers)


def _fallback_ticket(opp: Opportunity) -> str:
    lines = [f"TICKET {opp.route.upper()} — net {opp.net:+.2f} ({opp.roi_pct:.2f}%)"]
    for i, leg in enumerate(opp.legs, 1):
        lines.append(f"  {i}) {leg.action.upper()} {leg.units:.2f} {leg.base} @ {leg.rate:.4f} {leg.quote}")
    return "\n".join(lines)


# --------------------------------------------------------------- clipboard
def copy_to_clipboard(text: str) -> str | None:
    """Retorna o comando usado, ou None se não houver clipboard disponível."""
    system = platform.system()
    try:
        if system == "Windows":
            exe = shutil.which("clip")
            if exe:
                subprocess.run([exe], input=text.encode("utf-16le"), check=True)
                return "clip.exe"
        elif system == "Darwin":
            exe = shutil.which("pbcopy")
            if exe:
                subprocess.run([exe], input=text.encode("utf-8"), check=True)
                return "pbcopy"
        else:
            for name in ("wl-copy", "xclip", "xsel"):
                exe = shutil.which(name)
                if not exe:
                    continue
                args = [exe]
                if name == "xsel":
                    args += ["--clipboard", "--input"]
                elif name == "xclip":
                    args += ["-selection", "clipboard"]
                subprocess.run(args, input=text.encode("utf-8"), check=True)
                return name
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("clipboard indisponível: %s", exc)
    return None


# ------------------------------------------------------- digitação no jogo
def _input_structs():
    """INPUT canônico do Win32 (40 bytes em x64). SendInput exige cbSize exato, então a união
    precisa incluir MOUSEINPUT — struct só com KEYBDINPUT tem tamanho errado e falha silenciosa."""
    import ctypes

    PUL = ctypes.POINTER(ctypes.c_ulong)

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_ulong),
                    ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong), ("dwExtraInfo", PUL)]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong), ("dwExtraInfo", PUL)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", ctypes.c_ulong), ("wParamL", ctypes.c_short), ("wParamH", ctypes.c_ushort)]

    class INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("u", INPUT_UNION)]

    return ctypes, INPUT, KEYBDINPUT


def _send_key(scan: int, flags: int) -> int:
    ctypes, INPUT, KEYBDINPUT = _input_structs()
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.u.ki = KEYBDINPUT(wVk=0 if flags & KEYEVENTF_UNICODE else scan,
                          wScan=scan, dwFlags=flags, time=0, dwExtraInfo=None)
    return int(user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp)))


def type_text_windows(text: str, delay_ms: int = 12) -> int:
    """SendInput com eventos UNICODE: independente de layout de teclado, sem hook de janela."""
    sent = 0
    for ch in text:
        sent += _send_key(ord(ch), KEYEVENTF_UNICODE)
        sent += _send_key(ord(ch), KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
        if delay_ms:
            time.sleep(delay_ms / 1000.0)
    return sent


def press_enter_windows() -> int:
    sent = 0
    ctypes_, INPUT, KEYBDINPUT = _input_structs()
    user32 = ctypes_.windll.user32  # type: ignore[attr-defined]
    for flags in (0, KEYEVENTF_KEYUP):
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.u.ki = KEYBDINPUT(wVk=VK_RETURN, wScan=0, dwFlags=flags, time=0, dwExtraInfo=None)
        sent += int(user32.SendInput(1, ctypes_.byref(inp), ctypes_.sizeof(inp)))
    return sent


def manual_send(message: str, countdown_s: int = 3, send_enter: bool = True) -> str:
    """Um pressionar de ENTER aqui = uma mensagem no jogo. Nada é disparado por timer, por leitura
    de tela ou por evento do jogo — invocação manual, função única, uma ação."""
    if platform.system() != "Windows":
        return "digitação automática só existe no Windows; use --clipboard"
    print(f"Foque a janela do jogo com o chat aberto. Digitação em {countdown_s}s (Ctrl+C cancela).")
    try:
        for i in range(countdown_s, 0, -1):
            print(f"  {i}...", flush=True)
            time.sleep(1)
        input("  pressione ENTER para digitar a mensagem agora: ")
    except (KeyboardInterrupt, EOFError):
        return "cancelado pelo operador"
    typed = type_text_windows(message)
    if send_enter:
        press_enter_windows()
    return f"SendInput enviou {typed} eventos de tecla (enter={'sim' if send_enter else 'não'})"
