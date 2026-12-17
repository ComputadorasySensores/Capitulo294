import json, os, sys
from datetime import datetime, timedelta
from anthropic import Anthropic

carpeta = sys.argv[1] if len(sys.argv) > 1 else "."
MODELO = "claude-sonnet-5-5"
RTC_MIN = 631152000          # 2020-01-01 en segundos desde el año 2000

def leer_log(ruta):
    filas = []
    with open(ruta, encoding="utf-8") as f:
        for n, linea in enumerate(f, 1):
            linea = linea.strip()
            if not linea:
                continue
            try:
                filas.append(json.loads(linea))
            except ValueError:
                print(f"Línea {n} ignorada (dañada)")
    return filas

filas = leer_log(os.path.join(carpeta, "log.jsonl"))
boots = {f["b"]: f["rtc"] for f in filas if f["k"] == "boot"}

def hora(b, t_ms):
    rtc = boots.get(b, 0)
    if rtc > RTC_MIN:
        t = datetime(2000, 1, 1) + timedelta(seconds=rtc + t_ms / 1000)
        return t.strftime("%d/%m/%Y %H:%M:%S")
    return f"+{t_ms / 1000:.1f} s desde el arranque #{b}"

def muestras_ok(f):
    if not f.get("f"):
        return False
    ruta = os.path.join(carpeta, f["f"])
    return os.path.exists(ruta) and os.path.getsize(ruta) == f["n"] * 6

lineas = []
for f in filas:
    if f["k"] == "ev":
        lineas.append(
            f"- {hora(f['b'], f['t_ms'])} | EVENTO #{f['id']} {'+'.join(f['tipos'])}"
            f" | pico {f['pico_g']} g | mínimo {f['min_g']} g"
            f" | caída libre {f['caida_ms']} ms | sobre umbral {f['sobre_ms']} ms"
            f" | pico por eje X/Y/Z {f['pk_g']}"
            f" | muestras {'completas' if muestras_ok(f) else 'NO DISPONIBLES'}")
    elif f["k"] == "ori":
        lineas.append(
            f"- {hora(f['b'], f['t_ms'])} | ORIENTACIÓN {f['estado']}"
            f" | cara arriba {f['cara']} | inclinación {f['inc']}°")

resumen = "\n".join(lineas)
print(resumen, "\n")

SISTEMA = """Eres el analista de una caja negra para paquetes. Un ADXL345 (±16 g, 100 Hz)
con un ESP32 registró estos sucesos. Criterios del dispositivo:
- Impacto: magnitud > 2,5 g. A 100 Hz la cresta real puede ser mayor que el pico
  registrado, y valores de 12-14 g deben leerse como "al menos ese valor".
- Caída libre: magnitud < 0,3 g durante al menos 30 ms. 'caída libre' subestima la
  duración real (recorta el inicio y el final), así que no la uses para calcular alturas con precisión.
- Orientación: VOLCADO si la inclinación respecto a la posición de referencia supera 60°
  sostenida 3 s; vuelve a NORMAL por debajo de 40°.
- 'sobre umbral' es cuánto tiempo estuvo por encima de 2,5 g: pocos ms = golpe seco.
No inventes datos sobre el contenido del paquete ni sobre causas que los datos no respalden.
Si algo es incierto, decilo."""

PEDIDO = f"""Redacta en español un informe breve del trayecto:
1) resumen general, 2) eventos relevantes ordenados por gravedad, 3) qué pudo ocurrir en cada uno,
4) limitaciones de los datos.

Registro:
{resumen}"""

cliente = Anthropic()        # usa la variable de entorno ANTHROPIC_API_KEY
print("Consultando a Claude...")
r = cliente.messages.create(model=MODELO, max_tokens=16000, system=SISTEMA,
                            messages=[{"role": "user", "content": PEDIDO}])

print("Bloques recibidos:", [b.type for b in r.content])
print("stop_reason:", r.stop_reason)

informe = "".join(b.text for b in r.content if b.type == "text")
if not informe:
    print("La respuesta no trajo texto.")
else:
    print()
    print(informe)
    with open(os.path.join(carpeta, "informe.txt"), "w", encoding="utf-8") as f:
        f.write(informe)
    print("\nInforme guardado en informe.txt")
