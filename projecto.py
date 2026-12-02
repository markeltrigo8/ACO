from enum import Enum
from threading import Event, Thread, Timer, Lock
from gpiozero import Button, LED
from queue import Queue
import time
import visor_wc

# Pulsadores Lado A

GPIO_PULSADOR_A = 88 # Hay q cambiarlos
GPIO_LED_V_A = 1 # Hay q cambiarlos
GPIO_LED_A_A = 2 # Hay q cambiarlos
GPIO_LED_R_A = 3 # Hay q cambiarlos
GPIO_LED_PV_A = 2 # Hay que cambiar los numeros
GPIO_LED_PR_A = 2 # Hay que cambiar los numeros

#Pulsadores Lado B

GPIO_PULSADOR_B = 88 # Hay q cambiarlos
GPIO_LED_V_B = 1 # Hay q cambiarlos
GPIO_LED_A_B = 2 # Hay q cambiarlos
GPIO_LED_R_B = 3 # Hay q cambiarlos
GPIO_LED_PV_B = 2 # Hay que cambiar los numeros
GPIO_LED_PR_B = 2 # Hay que cambiar los numeros

cola = Queue()


class Semaforo:
    def __init__(self, leds):
        # leds = {"A": {"verde": led_verde_a, "amarillo": led_amarillo_a, "rojo": led_rojo_a}, "B": {...}}
        self.leds = leds
        self.lock = Lock()
        self.modo_seguro = False
        self.latido = time.monotonic()

    def poner(self, lado, color):
        """Único sitio donde el control enciende LEDs de un lado."""
        with self.lock:
            if self.modo_seguro:
                return                      # el control ya no manda
            for c, led in self.leds[lado].items():
                led.on() if c == color else led.off()

    def hay_conflicto(self):
        with self.lock:
            a_activo = self.leds["A"]["verde"].is_lit or self.leds["A"]["amarillo"].is_lit
            b_activo = self.leds["B"]["verde"].is_lit or self.leds["B"]["amarillo"].is_lit
            return a_activo and b_activo

    def forzar_seguro(self):
        with self.lock:
            self.modo_seguro = True
            for lado in self.leds.values():
                lado["verde"].off()
                lado["amarillo"].off()
                lado["rojo"].on()


class Fases(Enum):
    VERDE = 30
    AMARILLO = 2
    ROJO = 0

def vigilar_sensor(tipo, lado, sensor, cola, terminar):
    """Envía un evento a la cola cada vez que el sensor pasa de inactivo a activo."""
    estado_anterior = sensor.is_active

    while not terminar.wait(0.01):
        estado_actual = sensor.is_active

        if estado_actual and not estado_anterior:
            cola.put((tipo, lado, time.monotonic()))

        estado_anterior = estado_actual






def main():
    pulsador_a = Button(GPIO_PULSADOR_A, pull_up=False, bounce_time=None)
    pulsador_b = Button(GPIO_PULSADOR_B, pull_up=False, bounce_time=None)
    led_verde_a = LED(GPIO_LED_V_A)
    led_verde_b = LED(GPIO_LED_V_B)
    led_amarillo_a = LED(GPIO_LED_A_A)
    led_amarillo_b = LED(GPIO_LED_A_B)
    led_rojo_a = LED(GPIO_LED_R_A)
    led_rojo_b = LED(GPIO_LED_R_B)

    semaforo_a = Semaforo()

    # Los hilos depositan mensajes aquí; el hilo principal los recoge.
    cola = Queue()
    terminar = Event()

    LEDs_A = [led_verde_a, led_amarillo_a, led_rojo_a]
    LEDs_B = [led_verde_b, led_amarillo_b, led_rojo_b]
    sensores = [
        ("PULSADOR", "A", pulsador_a),
        ("PULSADOR", "B", pulsador_b),
        ("COCHE", "A"),
        ("COCHE", "B")
    ]

    
    hilos = [
        Thread(target = vigilar_sensor, 
               args=(tipo, lado, s, cola, terminar),
               name=f"{tipo}-{lado}", 
               daemon=True)
        for tipo, lado, s in sensores
    ]

    for hilo in hilos:
        hilo.start()

    temporizador = None

    try:

        while True:
            # get() bloquea sin consumir CPU hasta recibir un mensaje.
            tipo, jugador, instante = cola.get()

            if tipo == "SALIDA":
                instante_salida = instante
                led.on()
                print("¡YA!")

            elif tipo == "PULSACION":
                if instante_salida is None:
                    print(f"Falsa salida del jugador {jugador}")
                else:
                    reaccion_ms = (instante - instante_salida) * 1000
                    print(f"Gana el jugador {jugador}: {reaccion_ms:.1f} ms")

                break

    except KeyboardInterrupt:
        print("\nPrograma interrumpido.")

    finally:
        # Detenemos primero el Timer y después los hilos permanentes.
        if temporizador is not None:
            temporizador.cancel()
            temporizador.join()

        terminar.set()
        hilo_a.join()
        hilo_b.join()

        led.off()
        led.close()
        sensor_a.close()
        sensor_b.close()

        print("GPIO liberados.")


if __name__ == "__main__":
    main()