import json
import threading
import time
from collections import deque

import cv2
from ultralytics import YOLO

import os

# ----------------------------------------------------------------------
# Configuración
# ----------------------------------------------------------------------
CAMERA_SOURCE = 0          # 0 = cámara integrada; 1, 2, ruta de vídeo o URL RTSP
# Clases COCO que cuentan como "coche": 2 = car, 7 = truck (las pickups de juguete suelen salir como truck)
VEHICLE_CLASSES = [2, 7]
# True = detecta TODAS las clases y muestra su nombre, para ver qué "cree" YOLO que son los coches de juguete
DEBUG_ALL_CLASSES = False
CONF = 0.3                # los coches de juguete dan confianza baja; sube si hay falsos positivos
IMGSZ = 640                # resolución de inferencia: 640 para probar en el portátil; 320 solo si la Pi no llega
# Recorte (x1, y1, x2, y2) normalizado 0-1: la inferencia se hace solo sobre esa zona, así el coche
# ocupa más píxeles para el modelo. None = frame completo. Ajústalo a la zona donde pasan los coches.
CROP = None
TARGET_FPS = 4             # frames procesados por segundo (3-5 en la Pi)

# Zonas en coordenadas normalizadas (x1, y1, x2, y2) entre 0 y 1.
# Por defecto: mitad izquierda = lado A, mitad derecha = lado B.
# Ajústalas a como quede la cámara sobre la maqueta.
ZONES = {
    "A": (0.0, 0.0, 0.5, 1.0),
    "B": (0.5, 0.0, 1.0, 1.0),
}

# Histéresis
WINDOW = 5                 # nº de frames recientes que se miran
MIN_HITS = 2               # presente si se ve en >= MIN_HITS de los últimos WINDOW frames
ABSENT_AFTER = 1.0         # segundos sin verlo para pasar a ausente (sube a 2.0 si parpadea)

# Para exportar a NCNN en la Pi (más rápido): pon True una vez y se reutiliza
USE_NCNN = False

SHOW_WINDOW = bool(os.environ.get("DISPLAY"))   # sin pantalla -> False, con pantalla -> True

# MQTT: publica lo que ve la cámara (con cajas y zonas dibujadas) para verlo desde otro equipo
MQTT_ENABLED = True
MQTT_HOST = "localhost"            # donde corre Mosquitto (si es la propia Pi, "localhost")
MQTT_PORT = 1883
TOPIC_CAMARA = "semaforo/camara"   # JPEG binario
TOPIC_ESTADO = "semaforo/estado"   # JSON {"A": true, "B": false}, retenido
PUBLISH_WIDTH = 640                # ancho máximo del frame publicado
JPEG_QUALITY = 60                  # 40-80: menos = menos ancho de banda


# ----------------------------------------------------------------------
# MQTT
# ----------------------------------------------------------------------
class MqttPublisher:
    """Publica frames y estado. No bloquea si el broker no está disponible."""

    def __init__(self):
        import paho.mqtt.client as mqtt
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.connect_async(MQTT_HOST, MQTT_PORT)   # reintenta solo en segundo plano
        self.client.loop_start()

    def frame(self, frame):
        h, w = frame.shape[:2]
        if w > PUBLISH_WIDTH:
            frame = cv2.resize(frame, (PUBLISH_WIDTH, int(h * PUBLISH_WIDTH / w)))
        ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
        if ok:
            self.client.publish(TOPIC_CAMARA, jpg.tobytes(), qos=0)

    def estado(self, state):
        self.client.publish(TOPIC_ESTADO, json.dumps(state), qos=0, retain=True)

    def close(self):
        self.client.loop_stop()
        self.client.disconnect()


# ----------------------------------------------------------------------
# Estado compartido
# ----------------------------------------------------------------------
class ZoneState:
    """Histéresis de presencia para una zona."""

    def __init__(self):
        self.history = deque(maxlen=WINDOW)
        self.present = False
        self.last_seen = 0.0

    def update(self, detected: bool, now: float) -> bool:
        self.history.append(detected)
        if detected:
            self.last_seen = now
        if not self.present:
            if sum(self.history) >= MIN_HITS:
                self.present = True
        else:
            if now - self.last_seen > ABSENT_AFTER:
                self.present = False
                self.history.clear()
        return self.present


class LatestFrameReader(threading.Thread):
    """Lee la cámara a su ritmo y guarda solo el último frame.

    Evita el retraso por cola: si la inferencia tarda más que el intervalo
    entre frames, OpenCV acumula frames viejos y lo que ves va "del pasado".
    """

    def __init__(self, source):
        super().__init__(daemon=True)
        self.cap = cv2.VideoCapture(source)
        self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        self._lock = threading.Lock()
        self._frame = None
        self._running = True

    def opened(self):
        return self.cap.isOpened()

    def run(self):
        while self._running:
            ret, frame = self.cap.read()
            if not ret:
                time.sleep(0.01)
                continue
            with self._lock:
                self._frame = frame

    def latest(self):
        with self._lock:
            return None if self._frame is None else self._frame.copy()

    def stop(self):
        self._running = False
        self.join(timeout=1)
        self.cap.release()


class CarDetector(threading.Thread):
    """Hilo que lee la cámara, detecta coches y publica el estado por lado.

    Uso desde el resto del programa:
        det = CarDetector(); det.start()
        det.get_state()  ->  {"A": True, "B": False}
        det.state_queue  ->  Queue opcional con cambios de estado
    """

    def __init__(self, state_queue=None):
        super().__init__(daemon=True)
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._zones = {name: ZoneState() for name in ZONES}
        self._state = {name: False for name in ZONES}
        self.state_queue = state_queue  # queue.Queue opcional

    # --- API pública ---
    def get_state(self):
        with self._lock:
            return dict(self._state)

    def stop(self):
        self._stop_event.set()

    # --- internos ---
    @staticmethod
    def _zone_of(cx, cy, w, h):
        for name, (x1, y1, x2, y2) in ZONES.items():
            if x1 * w <= cx <= x2 * w and y1 * h <= cy <= y2 * h:
                return name
        return None

    def _load_model(self):
        model = YOLO("yolov5n.pt")
        if USE_NCNN:
            path = model.export(format="ncnn", imgsz=IMGSZ)
            model = YOLO(path)
        return model

    def run(self):
        model = self._load_model()
        reader = LatestFrameReader(CAMERA_SOURCE)
        if not reader.opened():
            raise RuntimeError("No se pudo abrir la cámara.")
        reader.start()

        publisher = None
        if MQTT_ENABLED:
            try:
                publisher = MqttPublisher()
            except Exception as e:   # p. ej. paho-mqtt no instalado: el detector sigue sin MQTT
                print(f"MQTT desactivado: {e}")

        period = 1.0 / TARGET_FPS
        try:
            while not self._stop_event.is_set():
                t0 = time.time()
                frame = reader.latest()
                if frame is None:
                    time.sleep(0.05)
                    continue
                h, w = frame.shape[:2]

                ox = oy = 0
                infer_img = frame
                if CROP:
                    cx1, cy1 = int(CROP[0] * w), int(CROP[1] * h)
                    cx2, cy2 = int(CROP[2] * w), int(CROP[3] * h)
                    infer_img = frame[cy1:cy2, cx1:cx2]
                    ox, oy = cx1, cy1

                results = model(
                    infer_img,
                    classes=None if DEBUG_ALL_CLASSES else VEHICLE_CLASSES,
                    conf=CONF, imgsz=IMGSZ, verbose=False,
                )

                detected = {name: False for name in ZONES}
                boxes_drawn = []
                for r in results:
                    for box in r.boxes:
                        x1, y1, x2, y2 = map(int, box.xyxy[0])
                        x1, x2, y1, y2 = x1 + ox, x2 + ox, y1 + oy, y2 + oy
                        conf = float(box.conf[0])
                        label = model.names[int(box.cls[0])]
                        zone = self._zone_of((x1 + x2) // 2, (y1 + y2) // 2, w, h)
                        # En modo diagnóstico no se cuenta nada, solo se dibuja
                        if zone and not DEBUG_ALL_CLASSES:
                            detected[zone] = True
                        boxes_drawn.append((x1, y1, x2, y2, conf, label))

                now = time.time()
                new_state = {
                    name: self._zones[name].update(detected[name], now)
                    for name in ZONES
                }

                with self._lock:
                    changed = new_state != self._state
                    self._state = new_state
                if changed and self.state_queue is not None:
                    self.state_queue.put(dict(new_state))
                if changed and publisher:
                    publisher.estado(new_state)

                if SHOW_WINDOW or publisher:
                    self._draw(frame, boxes_drawn, new_state, w, h)
                if publisher:
                    publisher.frame(frame)
                if SHOW_WINDOW:
                    cv2.imshow("Detector de coches", frame)
                    if cv2.waitKey(1) & 0xFF == ord("q"):
                        self.stop()

                # Limita a TARGET_FPS
                sleep = period - (time.time() - t0)
                if sleep > 0:
                    time.sleep(sleep)
        finally:
            reader.stop()
            if publisher:
                publisher.close()
            if SHOW_WINDOW:
                cv2.destroyAllWindows()

    @staticmethod
    def _draw(frame, boxes, state, w, h):
        for name, (x1, y1, x2, y2) in ZONES.items():
            color = (0, 200, 255) if state[name] else (150, 150, 150)
            cv2.rectangle(frame, (int(x1 * w), int(y1 * h)),
                          (int(x2 * w) - 1, int(y2 * h) - 1), color, 2)
            cv2.putText(frame, f"Lado {name}: {'COCHE' if state[name] else 'libre'}",
                        (int(x1 * w) + 10, int(y1 * h) + 30),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.8, color, 2)
        if CROP:
            cv2.rectangle(frame, (int(CROP[0] * w), int(CROP[1] * h)),
                          (int(CROP[2] * w), int(CROP[3] * h)), (255, 0, 0), 1)
        for x1, y1, x2, y2, conf, label in boxes:
            cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 255, 0), 2)
            cv2.putText(frame, f"{label} {conf:.2f}", (x1, max(y1 - 8, 15)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)


# ----------------------------------------------------------------------
# Prueba independiente
# ----------------------------------------------------------------------
if __name__ == "__main__":
    detector = CarDetector()
    detector.start()
    try:
        last = None
        while detector.is_alive():
            state = detector.get_state()
            if state != last:
                print("Estado:", state)
                last = state
            time.sleep(0.2)
    except KeyboardInterrupt:
        detector.stop()
