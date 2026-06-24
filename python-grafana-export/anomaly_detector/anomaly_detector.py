"""
NICON Anomaly Detector — State-Aware Z-Score

Legge le metriche grezze dal Prometheus interno, calcola z-score
rispetto alla baseline dello stato operativo corrente, e ri-espone
i risultati come metriche Prometheus su un endpoint dedicato.

Le baseline vengono costruite incrementalmente: il servizio accumula
campioni raggruppati per stato e ricalcola media/stddev in modo
rolling. Non serve un passo offline di "raccolta baseline" — il
detector impara durante il funzionamento e diventa affidabile dopo
~30 minuti di dati per stato.
"""

import os
import time
import math
import json
import logging
import threading
from collections import defaultdict
from http.server import HTTPServer
from prometheus_client import Gauge, generate_latest, CONTENT_TYPE_LATEST
from prometheus_client.exposition import MetricsHandler
import urllib.request
import urllib.parse

# ---------------------------------------------------------------------------
# Configurazione
# ---------------------------------------------------------------------------
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")
DETECTOR_PORT = int(os.getenv("DETECTOR_PORT", "9687"))
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "10"))
ZSCORE_THRESHOLD = float(os.getenv("ZSCORE_THRESHOLD", "3.0"))
BASELINE_WINDOW = int(os.getenv("BASELINE_WINDOW", "500"))  # campioni per stato
BASELINE_FILE = os.getenv("BASELINE_FILE", "/var/lib/anomaly/baselines.json")
LOGLEVEL = os.getenv("LOGLEVEL", "INFO").upper()

logging.basicConfig(
    level=LOGLEVEL,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
log = logging.getLogger("anomaly_detector")

# Metriche che vogliamo monitorare (devono corrispondere ai browse_name
# normalizzati dal prometheus_exporter: spazi→_, minuscolo)
MONITORED_METRICS = [
    "pressure",
    "gas_flow_speed",
    "gas_pump_power",
    "oxygen_top",
    "oxygen_bottom",
    "oxygen_1_ppm",
    "oxygen_2_ppm",
    "dew_point_dryer",
    "dew_point_process_gas",
    "gas_temp",
    "platform",
    "build_chamber",
    "optical_bench",
    "collimator",
    "t_u",
    "t_ml",
    "t_mr",
    "t_ll",
    "t_lr",
    "oxygen_powder_supply",
    "oxygen_level_in_main_tank",
    "tank_weight",
    "dew_point_in_main_tank",
    "pfm_filter_pressure",
    "pfm_differential_pressure_",
    "compressed_air_inlet_pressure",
    "inert_gas_inlet_pressure",
]

# Metrica usata per determinare lo stato operativo
STATE_METRIC = "number"

# Mappa valori numerici dello stato a label leggibili.
# Il prometheus_exporter converte il valore OPC UA in float;
# CurrentState dalla macchina NICON è tipicamente un intero.
# Se la macchina espone una stringa, il gauge sarà 0 (non parsabile)
# e il detector userà "unknown" come stato. In quel caso puoi
# adattare la mappa qui sotto dopo aver osservato i valori reali.
STATE_LABELS = {
    0: "halted",
    1: "ready",
    2: "ended",
    3: "suspended",
    4: "running",
}

# ---------------------------------------------------------------------------
# Baseline rolling per stato
# ---------------------------------------------------------------------------
class RollingStats:
    """Calcola media e stddev incrementali con finestra fissa."""

    def __init__(self, window: int = 500):
        self.window = window
        self.values: list[float] = []

    def add(self, value: float):
        self.values.append(value)
        if len(self.values) > self.window:
            self.values.pop(0)

    @property
    def count(self) -> int:
        return len(self.values)

    @property
    def mean(self) -> float:
        if not self.values:
            return 0.0
        return sum(self.values) / len(self.values)

    @property
    def stddev(self) -> float:
        n = len(self.values)
        if n < 2:
            return 0.0
        m = self.mean
        variance = sum((x - m) ** 2 for x in self.values) / (n - 1)
        return math.sqrt(variance)

    def to_dict(self) -> dict:
        return {
            "count": self.count,
            "mean": self.mean,
            "stddev": self.stddev,
            "last_values": self.values[-5:],
        }


# baseline[metric_name][state_label] = RollingStats
baselines: dict[str, dict[str, RollingStats]] = defaultdict(
    lambda: defaultdict(lambda: RollingStats(BASELINE_WINDOW))
)

# ---------------------------------------------------------------------------
# Metriche Prometheus esposte dal detector
# ---------------------------------------------------------------------------
anomaly_zscore = Gauge(
    "nicon_anomaly_zscore",
    "Z-score del valore corrente rispetto alla baseline dello stato",
    ["sensor", "state"],
)
anomaly_breach = Gauge(
    "nicon_anomaly_breach",
    "1 se abs(zscore) supera la soglia, 0 altrimenti",
    ["sensor", "state"],
)
anomaly_raw_value = Gauge(
    "nicon_anomaly_raw_value",
    "Valore grezzo letto da Prometheus",
    ["sensor"],
)
anomaly_baseline_mean = Gauge(
    "nicon_anomaly_baseline_mean",
    "Media della baseline per sensore e stato",
    ["sensor", "state"],
)
anomaly_baseline_stddev = Gauge(
    "nicon_anomaly_baseline_stddev",
    "Stddev della baseline per sensore e stato",
    ["sensor", "state"],
)
anomaly_baseline_samples = Gauge(
    "nicon_anomaly_baseline_samples",
    "Numero di campioni nella baseline per sensore e stato",
    ["sensor", "state"],
)
detector_current_state = Gauge(
    "nicon_detector_current_state_id",
    "ID numerico dello stato operativo corrente",
)
detector_state_label = Gauge(
    "nicon_detector_state",
    "Stato operativo corrente (1 = attivo)",
    ["state"],
)

# ---------------------------------------------------------------------------
# Query Prometheus
# ---------------------------------------------------------------------------
def query_prometheus(promql: str) -> float | None:
    """Esegue una query istantanea su Prometheus e ritorna il primo valore."""
    try:
        url = f"{PROMETHEUS_URL}/api/v1/query"
        params = urllib.parse.urlencode({"query": promql})
        req = urllib.request.Request(f"{url}?{params}")
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())

        results = data.get("data", {}).get("result", [])
        if not results:
            return None

        # Prende il primo risultato, secondo elemento della coppia [timestamp, value]
        value_str = results[0]["value"][1]
        return float(value_str)
    except Exception as e:
        log.debug(f"Query Prometheus fallita per '{promql}': {e}")
        return None


def get_current_state() -> str:
    """Legge lo stato operativo corrente dalla metrica Prometheus."""
    raw = query_prometheus(f'{STATE_METRIC}{{job="opcua_exporter"}}')
    if raw is None:
        return "unknown"
    state_id = int(raw)
    detector_current_state.set(state_id)
    label = STATE_LABELS.get(state_id, f"state_{state_id}")

    # Reset tutte le label di stato, poi setta quella corrente
    for sl in STATE_LABELS.values():
        detector_state_label.labels(state=sl).set(0)
    detector_state_label.labels(state=label).set(1)

    return label


def get_metric_value(metric_name: str) -> float | None:
    """Legge il valore corrente di una metrica dal Prometheus."""
    return query_prometheus(f'{metric_name}{{job="opcua_exporter"}}')


# ---------------------------------------------------------------------------
# Loop principale
# ---------------------------------------------------------------------------
def detection_loop():
    """Ciclo continuo: leggi stato → leggi metriche → calcola z-score → aggiorna gauge."""
    log.info(
        f"Avvio detection loop: poll ogni {POLL_INTERVAL}s, "
        f"soglia z-score={ZSCORE_THRESHOLD}, finestra baseline={BASELINE_WINDOW} campioni"
    )

    min_samples_for_alert = 30  # servono almeno 30 campioni per stato prima di alertare

    while True:
        try:
            state = get_current_state()
            log.debug(f"Stato corrente: {state}")

            for metric in MONITORED_METRICS:
                value = get_metric_value(metric)
                if value is None:
                    continue

                anomaly_raw_value.labels(sensor=metric).set(value)

                # Aggiorna la baseline per questo stato
                stats = baselines[metric][state]
                stats.add(value)

                # Esponi statistiche baseline
                anomaly_baseline_mean.labels(sensor=metric, state=state).set(stats.mean)
                anomaly_baseline_stddev.labels(sensor=metric, state=state).set(stats.stddev)
                anomaly_baseline_samples.labels(sensor=metric, state=state).set(stats.count)

                # Calcola z-score solo se abbiamo abbastanza campioni
                if stats.count < min_samples_for_alert:
                    anomaly_zscore.labels(sensor=metric, state=state).set(0)
                    anomaly_breach.labels(sensor=metric, state=state).set(0)
                    log.debug(
                        f"{metric}[{state}]: in fase di apprendimento "
                        f"({stats.count}/{min_samples_for_alert} campioni)"
                    )
                    continue

                stddev = stats.stddev
                if stddev < 1e-9:
                    # Valore perfettamente costante → nessuna anomalia possibile
                    zscore = 0.0
                else:
                    zscore = (value - stats.mean) / stddev

                anomaly_zscore.labels(sensor=metric, state=state).set(zscore)

                is_breach = 1.0 if abs(zscore) > ZSCORE_THRESHOLD else 0.0
                anomaly_breach.labels(sensor=metric, state=state).set(is_breach)

                if is_breach:
                    log.warning(
                        f"ANOMALIA: {metric}[{state}] "
                        f"valore={value:.2f} media={stats.mean:.2f} "
                        f"stddev={stats.stddev:.2f} zscore={zscore:.2f}"
                    )

        except Exception as e:
            log.error(f"Errore nel detection loop: {e}", exc_info=True)

        time.sleep(POLL_INTERVAL)


# ---------------------------------------------------------------------------
# Persistenza baseline (opzionale, per non ripartire da zero al restart)
# ---------------------------------------------------------------------------
def save_baselines():
    """Salva le baseline su disco in formato JSON."""
    try:
        os.makedirs(os.path.dirname(BASELINE_FILE), exist_ok=True)
        data = {}
        for metric, states in baselines.items():
            data[metric] = {}
            for state, stats in states.items():
                data[metric][state] = {
                    "mean": stats.mean,
                    "stddev": stats.stddev,
                    "count": stats.count,
                    "values": stats.values,
                }
        with open(BASELINE_FILE, "w") as f:
            json.dump(data, f, indent=2)
        log.info(f"Baseline salvate in {BASELINE_FILE}")
    except Exception as e:
        log.error(f"Errore salvataggio baseline: {e}")


def load_baselines():
    """Carica le baseline da disco se esistono."""
    try:
        if not os.path.exists(BASELINE_FILE):
            log.info("Nessuna baseline salvata trovata, parto da zero")
            return
        with open(BASELINE_FILE) as f:
            data = json.load(f)
        for metric, states in data.items():
            for state, info in states.items():
                stats = baselines[metric][state]
                stats.values = info.get("values", [])
        log.info(
            f"Baseline caricate da {BASELINE_FILE}: "
            f"{len(data)} metriche, "
            f"{sum(len(s) for s in data.values())} combinazioni metrica/stato"
        )
    except Exception as e:
        log.error(f"Errore caricamento baseline: {e}")


def periodic_save(interval: int = 300):
    """Salva le baseline ogni N secondi in background."""
    while True:
        time.sleep(interval)
        save_baselines()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    log.info(f"NICON Anomaly Detector avviato")
    log.info(f"Prometheus: {PROMETHEUS_URL}")
    log.info(f"Endpoint metriche: :{DETECTOR_PORT}/metrics")
    log.info(f"Metriche monitorate: {len(MONITORED_METRICS)}")

    # Carica baseline precedenti se disponibili
    load_baselines()

    # Avvia salvataggio periodico baseline in background
    save_thread = threading.Thread(target=periodic_save, daemon=True)
    save_thread.start()

    # Avvia HTTP server per esporre /metrics
    server = HTTPServer(("0.0.0.0", DETECTOR_PORT), MetricsHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    log.info(f"HTTP server avviato su :{DETECTOR_PORT}")

    # Loop di detection (blocca il thread principale)
    try:
        detection_loop()
    except KeyboardInterrupt:
        log.info("Shutdown richiesto")
        save_baselines()


if __name__ == "__main__":
    main()