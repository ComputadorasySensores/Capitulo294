from machine import Pin, I2C
from time import sleep_ms, ticks_ms, ticks_diff, time
from array import array
from math import sqrt, acos
import ustruct, json, os, gc

# ---------- Configuración ----------
ADDR = 0x53
PRE = 200            # 2 s antes del disparo (100 Hz)
POST = 100           # 1 s después del último disparo
MAXEV = 400          # ventana máxima por evento (4 s)
IMPACT_G = 2.5
FF_G = 0.3
FF_MIN = 3
RESERVA = 150000     # bytes libres mínimos para guardar muestras
MIN_LOG = 20000      # bytes libres mínimos para escribir algo
LOG = "log.jsonl"
CALIB = "calib.json"

IMP2 = int(IMPACT_G * 256) ** 2
FF2 = int(FF_G * 256) ** 2

# ---------- Sensor ----------
BW_RATE, POWER_CTL, DATA_FORMAT = 0x2C, 0x2D, 0x31
DATAX0, FIFO_CTL, FIFO_STATUS = 0x32, 0x38, 0x39

i2c = I2C(0, scl=Pin(22), sda=Pin(21), freq=400000)
buf = bytearray(6)

def wr(reg, val):
    i2c.writeto_mem(ADDR, reg, bytes([val]))

def init():
    wr(POWER_CTL, 0x00)
    wr(DATA_FORMAT, 0x0B)    # FULL_RES + ±16 g
    wr(BW_RATE, 0x0A)        # 100 Hz
    wr(FIFO_CTL, 0x00)
    wr(FIFO_CTL, 0x80)       # stream
    wr(POWER_CTL, 0x08)

def fifo_count():
    return i2c.readfrom_mem(ADDR, FIFO_STATUS, 1)[0] & 0x3F

def read_raw():
    i2c.readfrom_mem_into(ADDR, DATAX0, buf)
    return ustruct.unpack_from('<hhh', buf)

def calibrar(n=100):
    sx = sy = sz = 0
    for _ in range(n):
        while fifo_count() == 0:
            sleep_ms(2)
        x, y, z = read_raw()
        sx += x; sy += y; sz += z
    return round(sx / n), round(sy / n), round(sz / n) - 256

# ---------- Archivos ----------
def libre():
    s = os.statvfs("/")
    return s[0] * s[3]

def log(d):
    if libre() < MIN_LOG:
        print("AVISO: flash casi llena, no se escribe el log")
        return False
    with open(LOG, "a") as f:
        f.write(json.dumps(d) + "\n")
    return True

def contar():
    ne = nb = 0
    try:
        with open(LOG) as f:
            for linea in f:
                try:
                    k = json.loads(linea)["k"]
                except (ValueError, KeyError):
                    continue
                if k == "ev": ne += 1
                elif k == "boot": nb += 1
    except OSError:
        pass
    return ne, nb

def cargar_calib():
    try:
        with open(CALIB) as f:
            d = json.load(f)
        return d["ox"], d["oy"], d["oz"]
    except (OSError, ValueError, KeyError):
        return None

# ---------- Buffers y estado ----------
ring = array('h', [0] * (PRE * 3))
ev = array('h', [0] * (MAXEV * 3))
head = 0
filled = 0
total = 0

en_evento = False
ev_n = pre_n = post_left = 0
flags = 0
peak2 = 0
min2 = 1 << 30
ff_run = ff_best = 0
t_trig = 0
pend = False             # hay un evento terminado pendiente de guardar
cola = []                # mensajes de orientación pendientes de guardar
boot_n = 0
next_id = 0
ox = oy = oz = 0         # offsets (se cargan al arrancar)

def start_event():
    global en_evento, ev_n, pre_n, post_left, flags, peak2, min2, ff_best, t_trig
    k = head if filled == PRE else 0
    ev_n = 0
    peak2 = 0
    min2 = 1 << 30
    for _ in range(filled):
        j = k * 3
        o = ev_n * 3
        x, y, z = ring[j], ring[j + 1], ring[j + 2]
        ev[o] = x; ev[o + 1] = y; ev[o + 2] = z
        m2 = x * x + y * y + z * z
        if m2 > peak2: peak2 = m2
        if m2 < min2: min2 = m2
        ev_n += 1
        k += 1
        if k == PRE: k = 0
    pre_n = ev_n
    t_trig = (total - 1) * 10
    flags = 0
    ff_best = ff_run
    post_left = POST
    en_evento = True

def end_event():
    global en_evento, ff_run, pend
    en_evento = False
    ff_run = 0
    pend = True          # el guardado lo hace el bucle principal

def drenar():
    """Lee lo acumulado en la FIFO y lo guarda en el anillo, sin detectar
    eventos. Se llama entre escrituras lentas para que la FIFO no se desborde."""
    global head, filled, total
    for _ in range(fifo_count()):
        x, y, z = read_raw()
        x -= ox; y -= oy; z -= oz
        i = head * 3
        ring[i] = x; ring[i + 1] = y; ring[i + 2] = z
        head += 1
        if head == PRE: head = 0
        if filled < PRE: filled += 1
        total += 1
        ori_update(x, y, z)

def guardar():
    global pend, next_id
    t0 = ticks_ms()
    tipos = []
    if flags & 1: tipos.append("caida_libre")
    if flags & 2: tipos.append("impacto")

    # métricas extra calculadas sobre la ventana
    sobre = 0
    px = py = pz = 0
    for k in range(ev_n):
        o = k * 3
        x, y, z = ev[o], ev[o + 1], ev[o + 2]
        if x * x + y * y + z * z > IMP2: sobre += 1
        if abs(x) > px: px = abs(x)
        if abs(y) > py: py = abs(y)
        if abs(z) > pz: pz = abs(z)
    drenar()

    nombre = None
    if libre() > RESERVA + ev_n * 6:
        nombre = "ev_%04d.bin" % next_id
        with open(nombre, "wb") as f:
            f.write(memoryview(ev)[:ev_n * 3])   # int16 little-endian, x,y,z
        drenar()                                 # después del .bin

    log({"k": "ev", "id": next_id, "b": boot_n, "t_ms": t_trig,
         "tipos": tipos,
         "pico_g": round(sqrt(peak2) / 256, 2),
         "min_g": round(sqrt(min2) / 256, 2),
         "caida_ms": ff_best * 10,
         "sobre_ms": sobre * 10,
         "pk_g": [round(px / 256, 2), round(py / 256, 2), round(pz / 256, 2)],
         "n": ev_n, "pre": pre_n, "f": nombre})
    drenar()                                     # después del log

    print("EVENTO #%d %s | t=%.2f s | pico=%.2f g | min=%.2f g | caida=%d ms | %s | guardado en %d ms | libre %d KB"
          % (next_id, "+".join(tipos), t_trig / 1000, sqrt(peak2) / 256,
             sqrt(min2) / 256, ff_best * 10, nombre or "SIN MUESTRAS",
             ticks_diff(ticks_ms(), t0), libre() // 1024))
    next_id += 1
    pend = False
    gc.collect()

def process(x, y, z):
    global head, filled, total, ev_n, post_left, flags, peak2, min2, ff_run, ff_best
    i = head * 3
    ring[i] = x; ring[i + 1] = y; ring[i + 2] = z
    head += 1
    if head == PRE: head = 0
    if filled < PRE: filled += 1
    total += 1
    ori_update(x, y, z)

    m2 = x * x + y * y + z * z
    if m2 < FF2:
        ff_run += 1
    else:
        ff_run = 0
    ff_hit = ff_run >= FF_MIN
    imp_hit = m2 > IMP2

    if not en_evento:
        if ff_hit or imp_hit:
            start_event()
            if ff_hit: flags |= 1
            if imp_hit: flags |= 2
        return

    if ev_n < MAXEV:
        o = ev_n * 3
        ev[o] = x; ev[o + 1] = y; ev[o + 2] = z
        ev_n += 1
    if m2 > peak2: peak2 = m2
    if m2 < min2: min2 = m2
    if ff_run > ff_best: ff_best = ff_run
    if ff_hit: flags |= 1
    if imp_hit: flags |= 2
    if ff_hit or imp_hit:
        post_left = POST
    else:
        post_left -= 1
    if post_left <= 0 or ev_n >= MAXEV:
        end_event()

# ---------- Orientación / vuelco ----------
ORI_N = 100
REP_MIN2 = int(0.8 * 256) ** 2
REP_MAX2 = int(1.2 * 256) ** 2
INC_ON = 60
INC_OFF = 40
CONF = 3

o_sx = o_sy = o_sz = o_n = 0
ref = None
refm = 0
volcado = False
cand_n = 0

def cara(ax, ay, az):
    if abs(ax) >= abs(ay) and abs(ax) >= abs(az):
        return "+X" if ax > 0 else "-X"
    if abs(ay) >= abs(az):
        return "+Y" if ay > 0 else "-Y"
    return "+Z" if az > 0 else "-Z"

def ori_update(x, y, z):
    global o_sx, o_sy, o_sz, o_n, ref, refm, volcado, cand_n
    o_sx += x; o_sy += y; o_sz += z; o_n += 1
    if o_n < ORI_N:
        return
    ax, ay, az = o_sx // ORI_N, o_sy // ORI_N, o_sz // ORI_N
    o_sx = o_sy = o_sz = o_n = 0
    m2 = ax * ax + ay * ay + az * az
    if m2 < REP_MIN2 or m2 > REP_MAX2:
        cand_n = 0
        return
    if ref is None:
        ref = (ax, ay, az)
        refm = sqrt(m2)
        print("ORIENT referencia: %s arriba" % cara(ax, ay, az))
        cola.append({"k": "ori", "b": boot_n, "t_ms": total * 10,
                     "estado": "REF", "cara": cara(ax, ay, az), "inc": 0})
        return
    c = (ax * ref[0] + ay * ref[1] + az * ref[2]) / (sqrt(m2) * refm)
    c = max(-1.0, min(1.0, c))
    ang = acos(c) * 57.2958
    objetivo = ang > (INC_OFF if volcado else INC_ON)
    if objetivo != volcado:
        cand_n += 1
        if cand_n >= CONF:
            volcado = objetivo
            cand_n = 0
            estado = "VOLCADO" if volcado else "NORMAL"
            print("ORIENT %s | cara arriba=%s | inclinacion=%.0f grados | t=%.1f s"
                  % (estado, cara(ax, ay, az), ang, total / 100))
            cola.append({"k": "ori", "b": boot_n, "t_ms": total * 10,
                         "estado": estado, "cara": cara(ax, ay, az),
                         "inc": int(ang)})
    else:
        cand_n = 0

# ---------- Programa ----------
init()
sleep_ms(100)

c = cargar_calib()
if c is None:
    print("Sin calibracion guardada. Placa quieta y nivelada, calibro en 3 s...")
    sleep_ms(3000)
    c = calibrar()
    with open(CALIB, "w") as f:
        json.dump({"ox": c[0], "oy": c[1], "oz": c[2]}, f)
    print("Calibracion guardada en", CALIB)
ox, oy, oz = c
print("Offsets (LSB):", ox, oy, oz)

ne, nb = contar()
next_id = ne
boot_n = nb + 1
log({"k": "boot", "b": boot_n, "rtc": time(), "ofs": [ox, oy, oz]})
print("Arranque #%d | eventos previos: %d | libre: %d KB" % (boot_n, ne, libre() // 1024))
print("Vigilando... (impacto >%.1f g, caida libre <%.1f g)" % (IMPACT_G, FF_G))

# Vaciar la FIFO: descarta lo acumulado durante el arranque (log, prints)
wr(FIFO_CTL, 0x00)
wr(FIFO_CTL, 0x80)

while True:
    n = fifo_count()
    if n >= 30:
        print("AVISO: FIFO casi llena (%d)" % n)
    for _ in range(n):
        x, y, z = read_raw()
        process(x - ox, y - oy, z - oz)
        if pend:
            break                 # lo que quede en la FIFO se lee después de guardar
    if pend:
        guardar()
        if fifo_count() >= 31:
            print("AVISO: la FIFO se desbordo durante el guardado")
    while cola:
        t0 = ticks_ms()
        log(cola.pop(0))
        dt = ticks_diff(ticks_ms(), t0)
        if dt > 250:
            print("AVISO: escribir el log tardo %d ms" % dt)
        drenar()
    sleep_ms(20)