"""Cruce de semáforos con Raspberry Pi.

Uso:
    python semaforo.py   # GPIO + cámara (visor_wc.CarDetector) + publicación MQTT

Temas MQTT que publica este archivo (el detector publica semaforo/camara y semaforo/estado):
    semaforo/semaforos  JSON retenido {"coches": {"A": "verde", ...}, "peatones": {...}}
    semaforo/pulsador   JSON {"lado": "A"} en cada pulsación
    semaforo/log        texto, el mismo que sale por pantalla
"""
import json
import time
from queue import Empty, Queue
from threading import Event, Lock, Thread

from gpiozero import LED, Button

import visor_wc

# ----------------------------------------------------------------------
# Pines (BCM). >>> CÁMBIALOS por los de tu montaje <<<
# ----------------------------------------------------------------------
# Semáforo de coches = un LED RGB de ánodo común: se enciende con 0 (active_high=False)
#   verde = verde ON, rojo OFF | rojo = rojo ON, verde OFF | amarillo = ambos ON
GPIO_LED_R_A, GPIO_LED_V_A = 17, 27      # coches lado A
GPIO_LED_R_B, GPIO_LED_V_B = 5, 6        # coches lado B
# Semáforo de peatones: LEDs normales (se enciende con 1)
GPIO_LED_PR_A, GPIO_LED_PV_A = 22, 23    # peatones lado A
GPIO_LED_PR_B, GPIO_LED_PV_B = 13, 19    # peatones lado B
# Pulsadores de peatones (uno por lado)
GPIO_PULSADOR_A = 24
GPIO_PULSADOR_B = 26

COCHE_ACTIVE_HIGH = False    # ánodo común -> se enciende con 0
PEATON_ACTIVE_HIGH = True
PULSADOR_PULL_UP = False     # False = resistencia pull-down externa (como en tu borrador)

# ----------------------------------------------------------------------
# Tiempos (segundos)
# ----------------------------------------------------------------------
VERDE_S = 30           # duración del verde con tráfico normal
MIN_VERDE_S = 5        # un verde nunca dura menos de esto
AMARILLO_S = 2
TODO_ROJO_S = 1        # margen con los dos lados en rojo
TIMEOUT_LATIDO_S = 3   # si el control no da señales de vida, modo seguro

# ----------------------------------------------------------------------
# MQTT (Mosquitto en la propia Pi)
# ----------------------------------------------------------------------
MQTT_HOST = "localhost"
MQTT_PORT = 1883
TOPIC_SEMAFOROS = "semaforo/semaforos"
TOPIC_PULSADOR = "semaforo/pulsador"
TOPIC_LOG = "semaforo/log"

_bus = None


def iniciar_mqtt():
    """Conecta con Mosquitto en segundo plano. Si falla, el cruce sigue funcionando sin web."""
    global _bus
    try:
        import paho.mqtt.client as mqtt
        _bus = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        _bus.connect_async(MQTT_HOST, MQTT_PORT)   # reintenta solo si el broker no está
        _bus.loop_start()
    except Exception as e:
        _bus = None
        print(f"MQTT desactivado: {e}", flush=True)


def cerrar_mqtt():
    if _bus is not None:
        _bus.loop_stop()
        _bus.disconnect()


def publicar(tema, valor, retain=False):
    """Publica sin bloquear nunca el control del semáforo."""
    if _bus is None:
        return
    try:
        payload = valor if isinstance(valor, str) else json.dumps(valor)
        _bus.publish(tema, payload, qos=0, retain=retain)
    except Exception:
        pass


def log(msg):
    """Salida por pantalla y por MQTT (la web la muestra en 'Eventos')."""
    linea = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(linea, flush=True)
    publicar(TOPIC_LOG, linea)


def otro_lado(lado):
    return "B" if lado == "A" else "A"


# ----------------------------------------------------------------------
# Hardware: semáforos
# ----------------------------------------------------------------------
class Semaforo:
    """Único sitio donde se tocan los LEDs."""

    # (rojo, verde) de cada color
    COCHE = {"verde": (False, True), "amarillo": (True, True), "rojo": (True, False)}
    PEATON = {"verde": (False, True), "rojo": (True, False)}

    def __init__(self, coches, peatones):
        # coches / peatones = {"A": {"rojo": LED, "verde": LED}, "B": {...}}
        self.coches = coches
        self.peatones = peatones
        self.lock = Lock()
        self.modo_seguro = False
        self.latido = time.monotonic()
        self.estado_coche = {"A": "?", "B": "?"}
        self.estado_peaton = {"A": "?", "B": "?"}

    @staticmethod
    def _aplicar(leds, rojo, verde):
        leds["rojo"].on() if rojo else leds["rojo"].off()
        leds["verde"].on() if verde else leds["verde"].off()

    def _resumen(self):
        c, p = self.estado_coche, self.estado_peaton
        return (f"Coches A:{c['A']:<8} B:{c['B']:<8} | "
                f"Peatones A:{p['A']:<5} B:{p['B']:<5}")

    def _snapshot(self):
        """Copia del estado para publicarlo fuera del lock (llamar con el lock cogido)."""
        return {"coches": dict(self.estado_coche), "peatones": dict(self.estado_peaton)}

    def poner_coche(self, lado, color):
        with self.lock:
            if self.modo_seguro:
                return
            self._aplicar(self.coches[lado], *self.COCHE[color])
            self.estado_coche[lado] = color
            resumen = self._resumen()
            snap = self._snapshot()
        publicar(TOPIC_SEMAFOROS, snap, retain=True)
        log(resumen)

    def poner_peaton(self, lado, color):
        with self.lock:
            if self.modo_seguro:
                return
            self._aplicar(self.peatones[lado], *self.PEATON[color])
            self.estado_peaton[lado] = color
            resumen = self._resumen()
            snap = self._snapshot()
        publicar(TOPIC_SEMAFOROS, snap, retain=True)
        log(resumen)

    def hay_conflicto(self):
        """Verde (o amarillo) en los dos lados, o peatón y coches del mismo lado en verde."""
        with self.lock:
            verdes = [l for l in self.coches if self.coches[l]["verde"].is_lit]
            if len(verdes) > 1:
                return True
            return any(self.coches[l]["verde"].is_lit and self.peatones[l]["verde"].is_lit
                       for l in self.coches)

    def forzar_seguro(self, motivo):
        with self.lock:
            if self.modo_seguro:
                return
            self.modo_seguro = True
            for l in self.coches:
                self._aplicar(self.coches[l], *self.COCHE["rojo"])
                self._aplicar(self.peatones[l], *self.PEATON["rojo"])
                self.estado_coche[l] = "rojo"
                self.estado_peaton[l] = "rojo"
            snap = self._snapshot()
        publicar(TOPIC_SEMAFOROS, snap, retain=True)
        log(f"!!! MODO SEGURO ({motivo}): todo en rojo")


def vigilante(sem, terminar):
    """Hilo independiente: si hay conflicto o el control se cuelga, todo a rojo."""
    while not terminar.wait(0.05):
        if sem.modo_seguro:
            continue
        if sem.hay_conflicto():
            sem.forzar_seguro("conflicto de verdes")
        elif time.monotonic() - sem.latido > TIMEOUT_LATIDO_S:
            sem.forzar_seguro("el control no responde")


# ----------------------------------------------------------------------
# Lógica de control
# ----------------------------------------------------------------------
def esperar(sem, terminar, segundos):
    """Espera segundos dando señal de vida al vigilante."""
    fin = time.monotonic() + segundos
    while not terminar.is_set() and not sem.modo_seguro:
        sem.latido = time.monotonic()
        restante = fin - time.monotonic()
        if restante <= 0:
            return
        terminar.wait(min(0.05, restante))


def recoger_pulsaciones(cola, verde):
    """Vacía la cola. Devuelve True si pulsaron los peatones del lado que está en verde."""
    peaton = False
    try:
        while True:
            tipo, lado, _ = cola.get_nowait()
            if tipo != "PULSADOR":
                continue
            if lado == verde:
                if not peaton:
                    log(f"Pulsador {lado}: peatones esperando para cruzar")
                peaton = True
            else:
                log(f"Pulsador {lado}: sus peatones ya tienen verde, ignorado")
    except Empty:
        pass
    return peaton


def motivo_cambio(t, verde, coches, peaton):
    """Devuelve el motivo para ceder el verde al otro lado, o None si sigue en verde.

    - Nunca antes de MIN_VERDE_S.
    - Petición = coche esperando en el otro lado o peatón pulsando.
    - Con 30 s cumplidos y petición: cambia. Sin petición: se queda en verde.
    - Antes de 30 s: salta la cuenta solo si hay petición y nadie usa el verde.
    """
    if t < MIN_VERDE_S:
        return None
    if not (coches[otro_lado(verde)] or peaton):
        return None
    if t >= VERDE_S:
        return f"{VERDE_S} s cumplidos con petición"
    if not coches[verde]:
        return "nadie usa el verde y hay petición"
    return None


def ciclo(sem, detector, cola, terminar):
    verde = "A"
    aviso_detector = False

    # Arranque: todo en rojo
    for l in ("A", "B"):
        sem.poner_coche(l, "rojo")
        sem.poner_peaton(l, "rojo")
    esperar(sem, terminar, TODO_ROJO_S)

    while not terminar.is_set() and not sem.modo_seguro:
        otro = otro_lado(verde)

        # --- Fase verde de `verde` (el otro lado ya está en rojo) ---
        sem.poner_coche(verde, "verde")
        sem.poner_peaton(verde, "rojo")
        sem.poner_peaton(otro, "verde")
        log(f"--- Verde para el lado {verde} ---")
        inicio = time.monotonic()
        peaton = False

        while not terminar.is_set() and not sem.modo_seguro:
            sem.latido = time.monotonic()
            peaton = recoger_pulsaciones(cola, verde) or peaton

            if detector.is_alive():
                coches = detector.get_state()
            else:
                coches = {"A": True, "B": True}   # sin cámara: ciclo fijo de 30 s
                if not aviso_detector:
                    log("AVISO: detector caído, se usa ciclo fijo")
                    aviso_detector = True

            motivo = motivo_cambio(time.monotonic() - inicio, verde, coches, peaton)
            if motivo:
                log(f"Cambio de fase: {motivo}")
                break
            terminar.wait(0.05)

        if terminar.is_set() or sem.modo_seguro:
            break

        # --- Transición segura: peatones rojo -> amarillo -> rojo -> margen ---
        sem.poner_peaton(otro, "rojo")
        sem.poner_coche(verde, "amarillo")
        esperar(sem, terminar, AMARILLO_S)
        sem.poner_coche(verde, "rojo")
        esperar(sem, terminar, TODO_ROJO_S)

        verde = otro


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------
def main():
    cola = Queue()
    terminar = Event()

    iniciar_mqtt()

    def led_coche(pin):
        return LED(pin, active_high=COCHE_ACTIVE_HIGH, initial_value=False)

    def led_peaton(pin):
        return LED(pin, active_high=PEATON_ACTIVE_HIGH, initial_value=False)

    coches = {
        "A": {"rojo": led_coche(GPIO_LED_R_A), "verde": led_coche(GPIO_LED_V_A)},
        "B": {"rojo": led_coche(GPIO_LED_R_B), "verde": led_coche(GPIO_LED_V_B)},
    }
    peatones = {
        "A": {"rojo": led_peaton(GPIO_LED_PR_A), "verde": led_peaton(GPIO_LED_PV_A)},
        "B": {"rojo": led_peaton(GPIO_LED_PR_B), "verde": led_peaton(GPIO_LED_PV_B)},
    }
    pulsadores = {
        "A": Button(GPIO_PULSADOR_A, pull_up=PULSADOR_PULL_UP, bounce_time=0.05),
        "B": Button(GPIO_PULSADOR_B, pull_up=PULSADOR_PULL_UP, bounce_time=0.05),
    }

    def al_pulsar(lado):
        cola.put(("PULSADOR", lado, time.monotonic()))
        publicar(TOPIC_PULSADOR, {"lado": lado})   # la web cuenta todas, también las ignoradas

    for lado, boton in pulsadores.items():
        boton.when_pressed = lambda lado=lado: al_pulsar(lado)

    sem = Semaforo(coches, peatones)

    detector = visor_wc.CarDetector()
    detector.start()

    hilo_vigilante = Thread(target=vigilante, args=(sem, terminar),
                            name="vigilante", daemon=True)
    hilo_vigilante.start()

    try:
        ciclo(sem, detector, cola, terminar)
    except KeyboardInterrupt:
        log("Programa interrumpido.")
    finally:
        terminar.set()
        detector.stop()
        hilo_vigilante.join(timeout=1)
        for d in (*coches.values(), *peatones.values()):
            for led in d.values():
                led.close()
        for b in pulsadores.values():
            b.close()
        log("GPIO liberados.")
        cerrar_mqtt()


if __name__ == "__main__":
    main()
