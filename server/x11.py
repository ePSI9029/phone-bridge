"""Буфер обмена X11 и фокус gamescope через libX11 (в SteamOS нет xclip).

x11.py set            прочитать текст из stdin и держать его в CLIPBOARD, пока его не заменят
x11.py get            вывести текст из CLIPBOARD
x11.py focus :0 :1    вывести дисплей с фокусом клавиатуры в gamescope (пусто, если это не gamescope)
"""
import ctypes as C
import select
import sys
import time

X = C.CDLL("libX11.so.6")
UL, VP, I = C.c_ulong, C.c_void_p, C.c_int


class SelReq(C.Structure):
    _fields_ = [("type", I), ("serial", UL), ("send_event", I), ("display", VP), ("owner", UL),
                ("requestor", UL), ("selection", UL), ("target", UL), ("property", UL), ("time", UL)]


class SelNotify(C.Structure):
    _fields_ = [("type", I), ("serial", UL), ("send_event", I), ("display", VP), ("requestor", UL),
                ("selection", UL), ("target", UL), ("property", UL), ("time", UL)]


class PropEv(C.Structure):
    _fields_ = [("type", I), ("serial", UL), ("send_event", I), ("display", VP), ("window", UL),
                ("atom", UL), ("time", UL), ("state", I)]


class Event(C.Union):
    _fields_ = [("type", I), ("req", SelReq), ("sel", SelNotify), ("prop", PropEv), ("pad", C.c_long * 24)]


def fn(name, res, *args):
    f = getattr(X, name)
    f.restype, f.argtypes = res, args
    return f


OpenDisplay = fn("XOpenDisplay", VP, C.c_char_p)
CloseDisplay = fn("XCloseDisplay", I, VP)
Root = fn("XDefaultRootWindow", UL, VP)
CreateWin = fn("XCreateSimpleWindow", UL, VP, UL, I, I, C.c_uint, C.c_uint, C.c_uint, UL, UL)
InternAtom = fn("XInternAtom", UL, VP, C.c_char_p, I)
SetOwner = fn("XSetSelectionOwner", I, VP, UL, UL, UL)
GetOwner = fn("XGetSelectionOwner", UL, VP, UL)
Convert = fn("XConvertSelection", I, VP, UL, UL, UL, UL, UL)
ChangeProp = fn("XChangeProperty", I, VP, UL, UL, UL, I, I, VP, I)
DeleteProp = fn("XDeleteProperty", I, VP, UL, UL)
GetProp = fn("XGetWindowProperty", I, VP, UL, UL, C.c_long, C.c_long, I, UL, C.POINTER(UL),
             C.POINTER(I), C.POINTER(UL), C.POINTER(UL), C.POINTER(VP))
Free = fn("XFree", I, VP)
SelectInput = fn("XSelectInput", I, VP, UL, C.c_long)
NextEvent = fn("XNextEvent", I, VP, C.POINTER(Event))
Pending = fn("XPending", I, VP)
SendEvent = fn("XSendEvent", I, VP, UL, I, C.c_long, C.POINTER(Event))
Flush = fn("XFlush", I, VP)
ConnFd = fn("XConnectionNumber", I, VP)
MaxReq = fn("XMaxRequestSize", C.c_long, VP)

# Окно-получатель может закрыться посреди обмена: это не повод падать.
_handler = C.CFUNCTYPE(I, VP, VP)(lambda d, e: 0)
X.XSetErrorHandler(_handler)

PROPERTY_CHANGE = 1 << 22
SEL_CLEAR, SEL_REQUEST, SEL_NOTIFY, PROP_NOTIFY = 29, 30, 31, 28


def read_prop(d, win, prop, delete=False):
    """(тип, байты) свойства с 8-битными элементами."""
    out, off = b"", 0
    while True:
        typ, fmt, n, after, data = UL(), I(), UL(), UL(), VP()
        if GetProp(d, win, prop, off, 65536, int(delete), 0, typ, fmt, n, after, data):
            return 0, b""
        size = n.value * (C.sizeof(C.c_long) if fmt.value == 32 else fmt.value // 8)
        if data:
            out += C.string_at(data, size)
            Free(data)
        if not after.value or not n.value:
            return typ.value, out
        off += n.value * fmt.value // 32


def connect(name=None):
    d = OpenDisplay(name.encode() if name else None)
    if not d:
        sys.exit("нет доступа к X11")
    return d


def cmd_set():
    data = sys.stdin.buffer.read()
    d = connect()
    atom = lambda s: InternAtom(d, s.encode(), 0)
    w = CreateWin(d, Root(d), 0, 0, 1, 1, 0, 0, 0)
    clip, targets, utf8, incr = atom("CLIPBOARD"), atom("TARGETS"), atom("UTF8_STRING"), atom("INCR")
    texts = [utf8, atom("text/plain;charset=utf-8"), atom("text/plain")]
    SetOwner(d, clip, w, 0)
    if GetOwner(d, clip) != w:
        sys.exit("не удалось занять буфер обмена")
    print("ok", flush=True)
    limit = min(MaxReq(d) * 4 - 1024, 200_000)
    sending = {}  # (окно, свойство) -> [тип, смещение], передача частями (INCR)
    ev = Event()
    while True:
        NextEvent(d, ev)
        if ev.type == SEL_CLEAR:
            return
        if ev.type == PROP_NOTIFY and ev.prop.state == 1:
            key = (ev.prop.window, ev.prop.atom)
            if key in sending:
                typ, off = sending[key]
                part = data[off:off + limit]
                ChangeProp(d, key[0], key[1], typ, 8, 0, part, len(part))
                sending[key][1] += len(part)
                if not part:
                    del sending[key]
                Flush(d)
        elif ev.type == SEL_REQUEST:
            r = ev.req
            prop = r.property or r.target
            if r.target == targets:
                arr = (UL * (len(texts) + 1))(targets, *texts)
                ChangeProp(d, r.requestor, prop, 4, 32, 0, arr, len(arr))
            elif r.target in texts:
                if len(data) > limit:
                    SelectInput(d, r.requestor, PROPERTY_CHANGE)
                    ChangeProp(d, r.requestor, prop, incr, 32, 0, (UL * 1)(len(data)), 1)
                    sending[(r.requestor, prop)] = [r.target, 0]
                else:
                    ChangeProp(d, r.requestor, prop, r.target, 8, 0, data, len(data))
            else:
                prop = 0
            out = Event()
            out.sel.type, out.sel.requestor, out.sel.selection = SEL_NOTIFY, r.requestor, r.selection
            out.sel.target, out.sel.property, out.sel.time = r.target, prop, r.time
            SendEvent(d, r.requestor, 0, 0, out)
            Flush(d)


def wait(d, ev, pred, timeout=2.0):
    end = time.monotonic() + timeout
    while True:
        while Pending(d):
            NextEvent(d, ev)
            if pred(ev):
                return True
        left = end - time.monotonic()
        if left <= 0:
            return False
        select.select([ConnFd(d)], [], [], left)


def cmd_get():
    d = connect()
    atom = lambda s: InternAtom(d, s.encode(), 0)
    clip, prop, incr = atom("CLIPBOARD"), atom("PHONE_BRIDGE"), atom("INCR")
    if not GetOwner(d, clip):
        return
    w = CreateWin(d, Root(d), 0, 0, 1, 1, 0, 0, 0)
    SelectInput(d, w, PROPERTY_CHANGE)
    Convert(d, clip, atom("UTF8_STRING"), prop, w, 0)
    ev = Event()
    if not wait(d, ev, lambda e: e.type == SEL_NOTIFY) or not ev.sel.property:
        return
    typ, data = read_prop(d, w, prop)
    if typ == incr:
        data = b""
        DeleteProp(d, w, prop)
        Flush(d)
        while wait(d, ev, lambda e: e.type == PROP_NOTIFY and e.prop.atom == prop and e.prop.state == 0):
            _, part = read_prop(d, w, prop)
            DeleteProp(d, w, prop)
            Flush(d)
            if not part:
                break
            data += part
    sys.stdout.buffer.write(data)


def cmd_focus(names):
    for name in names:
        d = OpenDisplay(name.encode())
        if not d:
            continue
        for prop in (b"GAMESCOPE_KEYBOARD_FOCUS_DISPLAY", b"GAMESCOPE_FOCUS_DISPLAY"):
            a = InternAtom(d, prop, 1)
            raw = read_prop(d, Root(d), a)[1] if a else b""
            if raw:
                # Имя дисплея упаковано в 32-битные числа, а Xlib отдаёт их как long.
                words = (C.c_long * (len(raw) // 8)).from_buffer_copy(raw[:len(raw) // 8 * 8])
                s = b"".join((x & 0xFFFFFFFF).to_bytes(4, "little") for x in words).split(b"\0")[0]
                if s.startswith(b":"):
                    print(s.decode())
                    return
        # Первый Xwayland есть всегда, даже если фокуса пока нет.
        if InternAtom(d, b"GAMESCOPE_FOCUSED_WINDOW", 1):
            print(name)
            return
        CloseDisplay(d)


if __name__ == "__main__":
    {"set": cmd_set, "get": cmd_get, "focus": lambda: cmd_focus(sys.argv[2:])}[sys.argv[1]]()
