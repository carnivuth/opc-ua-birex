"""
Fake NICON Exporter — Simulatore di sensori per test anomaly detection.

Espone le stesse metriche del prometheus_exporter ma con valori
simulati e scenari di test configurabili:
- Valori normali stabili per costruire baseline
- Spike improvvisi su sensori selezionati
- Drift lento su un sensore
- Cambio di stato operativo della macchina

I parametri si controllano via API HTTP:
  GET  /scenario          → mostra lo scenario attivo
  POST /scenario/normal   → valori stabili (default)
  POST /scenario/spike    → spike su gas_temp e oxygen_1_ppm
  POST /scenario/drift    → drift lento su pfm_filter_pressure
  POST /scenario/state/N  → cambia stato operativo (0-4)
"""

import time
import math
import random
import threading
import logging
from http.server import HTTPServer, BaseHTTPRequestHandler
from prometheus_client import Gauge, generate_latest, CONTENT_TYPE_LATEST

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("fake_exporter")

# ── Configurazione valori "normali" per ogni sensore ──
# Formato: (media, oscillazione_normale)
SENSOR_DEFAULTS = {
    "pressure":                      (0.08,   0.02),
    "gas_flow_speed":                (0.0,    0.1),
    "gas_pump_power":                (0.0,    0.5),
    "oxygen_top":                    (22.5,   0.5),
    "oxygen_bottom":                 (20.0,   0.3),
    "oxygen_1_ppm":                  (228000, 500),
    "oxygen_2_ppm":                  (200000, 400),
    "dew_point_dryer":               (-79.0,  0.5),
    "dew_point_process_gas":         (-18.0,  0.3),
    "gas_temp":                      (26.5,   0.3),
    "platform":                      (31.0,   0.2),
    "build_chamber":                 (33.5,   0.2),
    "optical_bench":                 (23.8,   0.1),
    "collimator":                    (25.2,   0.1),
    "oxygen_powder_supply":          (1.9,    0.05),
    "oxygen_level_in_main_tank":     (2.2,    0.05),
    "tank_weight":                   (46.0,   0.3),
    "dew_point_in_main_tank":        (-22.5,  0.3),
    "pfm_filter_pressure":           (-0.28,  0.02),
    "pfm_differential_pressure_":    (0.0,    0.01),
    "compressed_air_inlet_pressure": (7.1,    0.1),
    "inert_gas_inlet_pressure":      (7.77,   0.05),
}

# Valori diversi per stato "running" (simulazione stampa)
RUNNING_OVERRIDES = {
    "gas_temp":         (65.0,  2.0),
    "gas_flow_speed":   (12.0,  0.5),
    "gas_pump_power":   (78.0,  2.0),
    "platform":         (195.0, 3.0),
    "build_chamber":    (55.0,  1.0),
    "pressure":         (12.0,  0.3),
    "oxygen_top":       (0.5,   0.1),
    "oxygen_bottom":    (0.3,   0.05),
    "oxygen_1_ppm":     (5000,  200),
    "oxygen_2_ppm":     (3000,  150),
}

# ── Stato globale ──
current_state = 2          # 2 = ended (default)
current_scenario = "normal"
scenario_start_time = time.time()

# ── Metriche Prometheus ──
gauges = {}
for name in SENSOR_DEFAULTS:
    gauges[name] = Gauge(name, f"Fake metric for {name}", ["node_id"])

state_gauge = Gauge("number", "Fake machine state", ["node_id"])

# ── Generazione valori ──
def get_sensor_value(sensor_name, elapsed):
    """Genera il valore per un sensore in base allo stato e allo scenario."""
    
    # Scegli i parametri base in funzione dello stato
    if current_state == 4 and sensor_name in RUNNING_OVERRIDES:
        mean, noise = RUNNING_OVERRIDES[sensor_name]
    else:
        mean, noise = SENSOR_DEFAULTS[sensor_name]
    
    # Valore base con rumore gaussiano
    value = mean + random.gauss(0, noise)
    
    # Applica lo scenario attivo
    if current_scenario == "spike":
        if sensor_name == "gas_temp" and 30 < elapsed < 60:
            value = mean + 15 * noise  # spike enorme per 30 secondi
        if sensor_name == "oxygen_1_ppm" and 45 < elapsed < 90:
            value = mean + 12 * noise
            
    elif current_scenario == "drift":
        if sensor_name == "pfm_filter_pressure":
            # Drift lineare: scende di 0.01 ogni 10 secondi
            drift = -0.01 * (elapsed / 10)
            value += drift
        if sensor_name == "collimator":
            # Drift sinusoidale lento
            drift = 0.5 * math.sin(elapsed / 120 * math.pi)
            value += drift
            
    elif current_scenario == "volatile":
        if sensor_name == "inert_gas_inlet_pressure":
            # Oscillazioni crescenti
            amplitude = noise * (1 + elapsed / 60)
            value = mean + random.gauss(0, amplitude)
    
    elif current_scenario == "correlation_break":
        if sensor_name == "gas_pump_power" and current_state == 4:
            value = RUNNING_OVERRIDES["gas_pump_power"][0] + random.gauss(0, 2)
        if sensor_name == "gas_flow_speed" and current_state == 4:
            # La pompa lavora normalmente ma il flusso non sale
            value = 2.0 + random.gauss(0, 0.3)

    return value

# ── Update loop ──
def update_metrics():
    """Aggiorna tutte le metriche ogni secondo."""
    global scenario_start_time
    
    while True:
        elapsed = time.time() - scenario_start_time
        
        # Aggiorna stato
        state_gauge.labels(node_id="ns=5;i=6013").set(current_state)
        
        # Aggiorna sensori
        for name, gauge in gauges.items():
            value = get_sensor_value(name, elapsed)
            # Usa node_id fittizio coerente col formato reale
            node_id = f"ns=6;i=fake_{name}"
            gauge.labels(node_id=node_id).set(value)
        
        time.sleep(5)

# ── HTTP Handler per metriche + controllo scenari ──
class FakeHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/metrics":
            output = generate_latest()
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE_LATEST)
            self.end_headers()
            self.wfile.write(output)
        elif self.path == "/scenario":
            msg = f"Scenario: {current_scenario}\nStato: {current_state} ({state_name()})\n"
            msg += f"Attivo da: {int(time.time() - scenario_start_time)}s\n\n"
            msg += "Scenari disponibili:\n"
            msg += "  POST /scenario/normal    - valori stabili\n"
            msg += "  POST /scenario/spike     - spike su gas_temp e oxygen_1_ppm\n"
            msg += "  POST /scenario/drift     - drift su pfm_filter_pressure e collimator\n"
            msg += "  POST /scenario/volatile  - oscillazioni crescenti su inert_gas_inlet_pressure\n"
            msg += "  POST /scenario/correlation_break - pompa gas attiva ma flusso basso\n"
            msg += "  POST /scenario/state/N   - cambia stato (0=halted,1=ready,2=ended,3=suspended,4=running)\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(msg.encode())
        else:
            self.send_response(404)
            self.end_headers()
    
    def do_POST(self):
        global current_scenario, current_state, scenario_start_time
        
        path = self.path.strip("/")
        
        if path.startswith("scenario/state/"):
            try:
                new_state = int(path.split("/")[-1])
                current_state = new_state
                scenario_start_time = time.time()
                msg = f"Stato cambiato a {new_state} ({state_name()})"
                log.info(msg)
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(msg.encode())
            except ValueError:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Stato non valido")
        elif path.startswith("scenario/"):
            scenario = path.split("/", 1)[1]
            if scenario in ("normal", "spike", "drift", "volatile", "correlation_break"):
                current_scenario = scenario
                scenario_start_time = time.time()
                msg = f"Scenario cambiato a '{scenario}'"
                log.info(msg)
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(msg.encode())
            else:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Scenario sconosciuto")
        else:
            self.send_response(404)
            self.end_headers()
    
    def log_message(self, format, *args):
        pass  # Silenzia i log HTTP


def state_name():
    names = {0: "halted", 1: "ready", 2: "ended", 3: "suspended", 4: "running"}
    return names.get(current_state, "unknown")


def main():
    log.info("Fake NICON Exporter avviato")
    log.info("Endpoint metriche: :9688/metrics")
    log.info("Controllo scenari: :9688/scenario")
    
    # Thread aggiornamento metriche
    t = threading.Thread(target=update_metrics, daemon=True)
    t.start()
    
    # HTTP server
    server = HTTPServer(("0.0.0.0", 9688), FakeHandler)
    log.info("HTTP server avviato su :9688")
    server.serve_forever()


if __name__ == "__main__":
    main()