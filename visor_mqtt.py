"""Visor remoto: muestra lo que ve la cámara de la Raspberry vía MQTT.

Uso (en tu portátil):
    pip install paho-mqtt opencv-python numpy
    python visor_mqtt.py 192.168.1.50        # IP de la Raspberry (donde corre Mosquitto)

Pulsa 'q' en la ventana para salir.
"""
import json
import sys
import threading

import cv2
import numpy as np
import paho.mqtt.client as mqtt

HOST = sys.argv[1] if len(sys.argv) > 1 else "localhost"
PORT = 1883
TOPIC_CAMARA = "semaforo/camara"
TOPIC_ESTADO = "semaforo/estado"

lock = threading.Lock()
ultimo_frame = None


def on_connect(client, userdata, flags, reason_code, properties):
    print(f"Conectado a {HOST}:{PORT} ({reason_code})")
    client.subscribe([(TOPIC_CAMARA, 0), (TOPIC_ESTADO, 0)])


def on_message(client, userdata, msg):
    global ultimo_frame
    if msg.topic == TOPIC_CAMARA:
        img = cv2.imdecode(np.frombuffer(msg.payload, np.uint8), cv2.IMREAD_COLOR)
        if img is not None:
            with lock:
                ultimo_frame = img
    elif msg.topic == TOPIC_ESTADO:
        print("Estado:", json.loads(msg.payload))


client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
client.on_connect = on_connect
client.on_message = on_message
client.connect_async(HOST, PORT)
client.loop_start()

try:
    while True:
        with lock:
            frame = None if ultimo_frame is None else ultimo_frame.copy()
        if frame is not None:
            cv2.imshow("Camara del semaforo (MQTT)", frame)
        if cv2.waitKey(30) & 0xFF == ord("q"):
            break
except KeyboardInterrupt:
    pass
finally:
    client.loop_stop()
    client.disconnect()
    cv2.destroyAllWindows()
