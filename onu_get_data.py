import re
import sys
import time
import csv
import os
import requests
from datetime import datetime, timedelta
import pytz # Librería para zonas horarias
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

# --- CONFIGURACIÓN ---
URL_BASE = os.getenv("ROUTER_URL", "tu_url_router")  # URL del router, p.ej. http://
USER = os.getenv("ROUTER_USER", "tu_usuario")
PASS = os.getenv("ROUTER_PASS", "tu_pass")
URL_API = os.getenv("URL_API", "tu_url_api")
API_KEY = os.getenv("API_KEY", "tu_api_key")
ZONA_HORARIA = pytz.timezone("Europe/Madrid") # Madrid, París, Roma...

# Tráfico WLAN/LAN
# ENVIAR_TRAFICO=1 -> envía también los datos WLAN y LAN (campo "Tipo": "wlan" / "lan").
#   Activarlo SOLO cuando get_onu_data.php guarde cada "Tipo" en su propio fichero;
#   si no, los registros de tráfico acabarían en el histórico PON.
# DEBUG_TRAFICO=1  -> muestra lo extraído y guarda capturas y HTML de cada paso en data/debug/
ENVIAR_TRAFICO = os.getenv("ENVIAR_TRAFICO", "0") == "1"
DEBUG_TRAFICO = os.getenv("DEBUG_TRAFICO", "0") == "1"

# Salida de los datos
# MODO_SALIDA=api   -> envía a URL_API (por defecto, producción/pre)
# MODO_SALIDA=csv   -> guarda en CSV en DATA_DIR (pruebas en local)
# MODO_SALIDA=ambos -> las dos cosas
MODO_SALIDA = os.getenv("MODO_SALIDA", "api").lower()
DATA_DIR = os.getenv("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))

# En modo debug, capturas y HTML de cada paso
DEBUG_DIR = os.path.join(DATA_DIR, "debug")

# Ruta de chromedriver: si no existe la del contenedor, Selenium lo busca solo (útil en local/Mac)
CHROMEDRIVER_PATH = os.getenv("CHROMEDRIVER_PATH", "/usr/bin/chromedriver")


# =====================================================================
#  EXTRACCIÓN DE TABLAS DE "LOCAL NETWORK"
# =====================================================================

# JS que localiza el contenido de un desplegable (h1.collapBar...) y devuelve
# sus tablas como listas de filas/celdas. Usa textContent para que funcione
# aunque el desplegable esté plegado (oculto).
JS_TABLAS_SECCION = r"""
const barId = arguments[0];
const bar = document.getElementById(barId);
if (!bar) return null;
const esBarra = el => el.matches && (el.matches('h1[class*="collapBar"]') || el.querySelector('h1[class*="collapBar"]'));
let node = bar;
while (node && !node.nextElementSibling) node = node.parentElement;
let sib = node ? node.nextElementSibling : null;
const nodos = [];
while (sib && !esBarra(sib)) { nodos.push(sib); sib = sib.nextElementSibling; }
const limpiar = t => (t || '').replace(/\s+/g, ' ').trim();
const tablas = [];
const ocultos = [];   // por bloque: {id_sin_sufijo: valor} de los <input type="hidden"> (p.ej. RXBytes:0)
// El F6640 pinta los bloques como div.colorTbl > div.colorTblRow > span (también se admiten <table>)
const valor = c => {
    const inp = c.matches('input, select') ? c : c.querySelector('input, select');
    return limpiar(c.textContent) || limpiar(c.getAttribute('title')) || (inp ? limpiar(inp.value) : '');
};
nodos.forEach(n => {
    const lista = n.matches('table, .colorTbl') ? [n] : Array.from(n.querySelectorAll('table, .colorTbl'));
    lista.forEach(t => {
        if (t.querySelector('table, .colorTbl')) return; // solo bloques "hoja"
        const filas = (t.matches('table')
                ? Array.from(t.rows).map(r => Array.from(r.cells))
                : Array.from(t.querySelectorAll(':scope > .colorTblRow')).map(r => Array.from(r.querySelectorAll(':scope > span'))))
            .map(celdas => celdas.map(valor))
            .filter(r => r.some(x => x !== ''));
        if (filas.length) {
            tablas.push(filas);
            const oc = {};
            t.querySelectorAll('input[type="hidden"]').forEach(i => { if (i.id) oc[i.id.split(':')[0]] = limpiar(i.value); });
            ocultos.push(oc);
        }
    });
});
// El router marca con DataHasBeenGot=1 las secciones cuyos datos ya ha cargado
const cargado = nodos.some(n => {
    const x = n.matches('input#DataHasBeenGot') ? n : n.querySelector('input[id="DataHasBeenGot"]');
    return x && x.value === '1';
});
return { tablas: tablas, ocultos: ocultos, cargado: cargado, html: nodos.map(n => n.outerHTML).join('\n') };
"""


def debug_captura(driver, nombre):
    """En modo debug guarda una captura de pantalla e informa de dónde está el navegador."""
    if not DEBUG_TRAFICO:
        return
    try:
        driver.switch_to.default_content()
        os.makedirs(DEBUG_DIR, exist_ok=True)
        ruta = os.path.join(DEBUG_DIR, f"{nombre}.png")
        driver.save_screenshot(ruta)
        with open(os.path.join(DEBUG_DIR, f"{nombre}.html"), "w", encoding="utf-8") as f:
            f.write(driver.page_source)
        n_frames = len(driver.find_elements(By.CSS_SELECTOR, "iframe, frame"))
        login = bool(driver.find_elements(By.ID, "Frm_Username"))
        print(f"   [debug] {nombre}: título='{driver.title}' · frames={n_frames} · "
              f"formulario de login visible={login} · captura en {ruta}")
    except Exception as e:
        print(f"   [debug] {nombre}: no se pudo capturar ({str(e).splitlines()[0][:80]})")


def _par(valor):
    """'747399/2474392' -> (747399, 2474392). Si no es numérico -> (None, None)."""
    m = re.match(r"^\s*(\d+)\s*/\s*(\d+)\s*$", valor or "")
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


def _a_dict(tabla):
    """Convierte las filas de una tabla en {etiqueta: valor}.
    Admite filas de 2 celdas (etiqueta, valor) y de 4 (etiqueta, valor, etiqueta, valor)."""
    d = {}
    for fila in tabla:
        for i in range(0, len(fila) - 1, 2):
            if fila[i]:
                d[fila[i]] = fila[i + 1]
    return d


def parsear_wlan(tablas):
    """Tablas de 'WLAN Status' -> {'Basico': {...}, 'SSID': [...]}"""
    basico, ssids = {}, []
    for t in tablas:
        cabecera = " ".join(t[0])
        m = re.search(r"SSID\s*(\d+)\s*\(([\d.]+)\s*GHz\)", cabecera, re.I)
        datos = _a_dict(t[1:])
        if m:
            pkt_rx, pkt_tx = _par(datos.get("Packets Received/Packets Sent"))
            bytes_rx, bytes_tx = _par(datos.get("Bytes Received/Bytes Sent"))
            ssids.append({
                "id": int(m.group(1)),
                "Banda": m.group(2),
                "Nombre": datos.get("SSID Name", ""),
                "Switch": datos.get("SSID Switch", ""),
                "Cifrado": datos.get("Encryption Type", ""),
                "MAC": datos.get("MAC Address", ""),
                "PktRx": pkt_rx, "PktTx": pkt_tx,
                "BytesRx": bytes_rx, "BytesTx": bytes_tx,
            })
        elif "basic" in cabecera.lower():
            basico = {
                "WLAN24": datos.get("WLAN (2.4GHz)", ""),
                "WLAN5": datos.get("WLAN (5GHz)", ""),
                "Canal24": datos.get("Channel (2.4GHz)", ""),
                "Canal5": datos.get("Channel (5GHz)", ""),
            }
    return {"Basico": basico, "SSID": ssids}


def _entero(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def parsear_clientes_wlan(res):
    """Fichas de 'WLAN Client Status' -> [{'Cliente': 'Client-1', 'MAC': ..., ...}, ...]"""
    clientes = []
    for t, oc in zip(res["tablas"], res.get("ocultos") or [{}] * len(res["tablas"])):
        cabecera = " ".join(t[0])
        if not cabecera.lower().startswith("client"):
            continue
        datos = _a_dict(t[1:])
        if not datos.get("MAC Address"):
            continue  # plantilla vacía oculta
        clientes.append({
            # "Client-1"...; si el router no lo numera, se numera por orden
            "Cliente": cabecera if re.search(r"\d", cabecera) else f"Client-{len(clientes) + 1}",
            "SSID": datos.get("SSID", ""),             # p.ej. SSID5
            "SSIDNombre": datos.get("SSID Name", ""),  # p.ej. Mapeto
            "Nombre": datos.get("Name", ""),
            "IPv4": datos.get("IPv4 Address", ""),
            "IPv6": datos.get("IPv6 Address", ""),
            "MAC": datos.get("MAC Address", ""),
            "MCS": datos.get("MCS", ""),
            "RSSI": datos.get("RSSI", ""),
            "TxRate": datos.get("TxRate", ""),
            "RxRate": datos.get("RxRate", ""),
            "Modo": datos.get("STA Mode", ""),
            "AnchoBanda": datos.get("Band Width", ""),
            "Ruido": datos.get("Noise", ""),
            "SNR": datos.get("SNR", ""),
            "TiempoConexion": datos.get("connection time", ""),
            "PktRx": _entero(oc.get("RXPackets")), "PktTx": _entero(oc.get("TXPackets")),
            "BytesRx": _entero(oc.get("RXBytes")), "BytesTx": _entero(oc.get("TXBytes")),
        })
    return clientes


def parsear_clientes_lan(res):
    """Fichas de 'LAN Client Status' -> [{'Cliente': 'Client-1', 'Puerto': 'LAN3', ...}, ...]
    En el router 'In' = recibido y 'Out' = enviado (igual que en LAN Information)."""
    clientes = []
    for t, oc in zip(res["tablas"], res.get("ocultos") or [{}] * len(res["tablas"])):
        cabecera = " ".join(t[0])
        if not cabecera.lower().startswith("client"):
            continue
        datos = _a_dict(t[1:])
        if not datos.get("MAC Address"):
            continue  # plantilla vacía oculta
        clientes.append({
            "Cliente": cabecera if re.search(r"\d", cabecera) else f"Client-{len(clientes) + 1}",
            "Puerto": datos.get("Port", ""),
            "Nombre": datos.get("Name", ""),
            "IPv4": datos.get("IPv4 Address", ""),
            "IPv6": datos.get("IPv6 Address", ""),
            "MAC": datos.get("MAC Address", ""),
            "PktRx": _entero(oc.get("InPkts")), "PktTx": _entero(oc.get("OutPkts")),
            "BytesRx": _entero(oc.get("InBytes")), "BytesTx": _entero(oc.get("OutBytes")),
        })
    return clientes


def resumen_trafico(wlan, lan):
    return (f"WLAN: {len(wlan['SSID']) if wlan else 0} SSID, {len(wlan['Clientes']) if wlan else 0} clientes · "
            f"LAN: {len(lan['Puertos']) if lan else 0} puertos, {len(lan['Clientes']) if lan else 0} clientes")


def parsear_lan(tablas):
    """Tablas de 'LAN Information' -> [{'Puerto': 'LAN1', ...}, ...]"""
    campos = {
        "Bytes Received/Sent": ("BytesRx", "BytesTx"),
        "Packets Received/Sent": ("PktRx", "PktTx"),
        "Unicast Packets Received/Sent": ("UniRx", "UniTx"),
        "Multicast Packets Received/Sent": ("MultiRx", "MultiTx"),
        "Error Packets Received/Sent": ("ErrRx", "ErrTx"),
        "Discard Packets Received/Sent": ("DiscRx", "DiscTx"),
    }
    puertos = []
    for t in tablas:
        datos = _a_dict(t)
        if "Ethernet Port" not in datos:
            continue
        if not datos["Ethernet Port"]:
            continue  # plantilla vacía oculta
        p = {"Puerto": datos["Ethernet Port"], "Estado": datos.get("Status", "")}
        for etiqueta, (k_rx, k_tx) in campos.items():
            p[k_rx], p[k_tx] = _par(datos.get(etiqueta))
        puertos.append(p)
    return puertos


def _tiene_datos(res):
    """True si la sección ya tiene contadores cargados (algún 'n/n')."""
    if not res:
        return False
    if res.get("cargado"):
        return True
    return any(_par(c)[0] is not None for t in res["tablas"] for f in t for c in f)


def leer_seccion(driver, bar_id, espera_max=10):
    """Busca el desplegable en la página o sus frames, lo despliega si sus
    datos aún no se han cargado, y devuelve sus tablas."""
    for ctx in ["main", 0, 1]:
        try:
            driver.switch_to.default_content()
            if ctx != "main":
                driver.switch_to.frame(ctx)
            res = driver.execute_script(JS_TABLAS_SECCION, bar_id)
            if res is None:
                if DEBUG_TRAFICO:
                    print(f"   [debug] {bar_id}: no está en el contexto {ctx}")
                continue  # el desplegable no está en este contexto
            if not _tiene_datos(res) and espera_max > 0:
                # Los desplegables 'collapBarWithDataTrans' cargan los datos al abrirse
                driver.execute_script("document.getElementById(arguments[0]).click();", bar_id)
                limite = time.time() + espera_max
                while time.time() < limite:
                    time.sleep(1)
                    res = driver.execute_script(JS_TABLAS_SECCION, bar_id)
                    if _tiene_datos(res):
                        break
            if DEBUG_TRAFICO:
                os.makedirs(DEBUG_DIR, exist_ok=True)
                ruta = os.path.join(DEBUG_DIR, f"{bar_id}.html")
                with open(ruta, "w", encoding="utf-8") as f:
                    f.write(res["html"])
                print(f"   [debug] {bar_id}: {len(res['tablas'])} tablas, HTML guardado en {ruta}")
            return res
        except Exception as e:
            if DEBUG_TRAFICO:
                print(f"   [debug] {bar_id} en contexto {ctx}: {str(e).strip().splitlines()[0][:80]}")
            continue
    return None


def get_trafico(driver):
    """Navega a Local Network y extrae WLAN Status, LAN Information, WLAN Client Status y LAN Client Status.
    Devuelve (wlan, lan); cualquiera puede ser None si falla.
      wlan = {"Basico": {...}, "SSID": [...], "Clientes": [...]}
      lan  = {"Puertos": [...], "Clientes": [...]}"""
    driver.switch_to.default_content()
    # Botón del menú: <a id="localnet" menupage="localNetStatus">Local Network</a>
    driver.execute_script("""
        const m = document.getElementById('localnet');
        if (m) { m.click(); }
        else { AjaxPageGet('/?_type=menuView&_tag=localNetStatus', '1'); }
    """)
    time.sleep(5)
    debug_captura(driver, "3_local_network")
    # Si el clic no cargó la página, se fuerza como con el resto de menús
    if leer_seccion(driver, "WLANStatusBar", espera_max=0) is None:
        driver.switch_to.default_content()
        driver.execute_script("AjaxPageGet('/?_type=menuView&_tag=localNetStatus', '1');")
        time.sleep(5)

    res_wlan = leer_seccion(driver, "WLANStatusBar")
    res_lan = leer_seccion(driver, "lan_infoBar")
    res_cli = leer_seccion(driver, "Wlan_ClientStatBar")
    res_cli_lan = leer_seccion(driver, "LANDevsBar")

    wlan = parsear_wlan(res_wlan["tablas"]) if res_wlan else None
    puertos = parsear_lan(res_lan["tablas"]) if res_lan else []
    if wlan is not None and not wlan["SSID"]:
        wlan = None
    if wlan is not None:
        wlan["Clientes"] = parsear_clientes_wlan(res_cli) if res_cli else []
    lan = {"Puertos": puertos, "Clientes": parsear_clientes_lan(res_cli_lan) if res_cli_lan else []} if puertos else None

    if DEBUG_TRAFICO:
        print(f"   [debug] WLAN: {wlan}")
        print(f"   [debug] LAN: {lan}")
        print(f"   [debug] {resumen_trafico(wlan, lan)}")
    return wlan, lan


# =====================================================================
#  CONSULTA COMPLETA
# =====================================================================

def get_full_stats():
    """Devuelve (pon, wlan, lan). pon es None si no se pudo leer el PON."""
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--remote-debugging-pipe")

    service = Service(executable_path=CHROMEDRIVER_PATH) if os.path.isfile(CHROMEDRIVER_PATH) else Service()
    driver = None
    # service = Service(executable_path="/usr/bin/chromedriver")
    # driver = webdriver.Chrome(service=service, options=options)

    # Obtener hora actual en la zona horaria configurada
    ahora = datetime.now(ZONA_HORARIA)
    data = {
        "Fecha": ahora.strftime('%Y-%m-%d %H:%M:%S'), "Model": "N/A", "SN": "N/A",
        "State": "N/A", "Rx": "0", "Tx": "0", "Volt": "0", "Bias": "0", "Temp": "0"
    }
    wlan = lan = None

    try:
        print(f"\n[{data['Fecha']}] Iniciando consulta programada...")
        driver = webdriver.Chrome(service=service, options=options)
        wait = WebDriverWait(driver, 15)

        # 1. LOGIN
        driver.get(URL_BASE)
        wait.until(EC.presence_of_element_located((By.ID, "Frm_Username"))).send_keys(USER)
        driver.find_element(By.ID, "Frm_Password").send_keys(PASS)
        driver.execute_script("document.getElementById('LoginId').click();")

        # 2. NAVEGACIÓN (Ajustada a lo que nos funcionó)
        time.sleep(5)
        debug_captura(driver, "1_tras_login")
        driver.switch_to.default_content()
        driver.execute_script("AjaxPageGet('/?_type=menuView&_tag=ponopticalinfo', '1');")
        time.sleep(5)

        # 3. EXTRACCIÓN
        ids_router = {
            "State": "RegStatus", "Rx": "RxPower", "Tx": "TxPower",
            "Volt": "Volt", "Bias": "Current", "Temp": "Temp"
        }

        debug_captura(driver, "2_pagina_pon")
        found = False
        for ctx in ["main", 0, 1]:
            try:
                driver.switch_to.default_content()
                if ctx != "main": driver.switch_to.frame(ctx)

                rx_val = driver.find_element(By.ID, "RxPower").text or driver.find_element(By.ID, "RxPower").get_attribute("value")
                if rx_val:
                    for key, id_html in ids_router.items():
                        try:
                            el = driver.find_element(By.ID, id_html)
                            val = el.text or el.get_attribute("value") or "0"
                            data[key] = val.replace("dBm","").replace("mV","").replace("mA","").replace("°C","").strip()
                        except: pass
                    found = True
                    break
            except: continue


        # ids_device = {
        #     "Model": "ModelName",
        #     "SN": "SerialNumber"
        # }

        # print("   Navegando a Management & Diagnosis para Modelo y SN...")
        # Usamos el ID que encontraste: mgrAndDiag
        btn_diag = wait.until(EC.element_to_be_clickable((By.ID, "mgrAndDiag")))
        driver.execute_script("arguments[0].click();", btn_diag)

        # Forzamos la carga de la página de estado del sistema (statusMgr)
        driver.execute_script("AjaxPageGet('/?_type=menuView&_tag=statusMgr', '1');")
        time.sleep(5)

        # Extraemos Modelo y SN
        for ctx in ["main", 0, 1]:
            try:
                driver.switch_to.default_content()
                if ctx != "main": driver.switch_to.frame(ctx)

                # Buscamos por los IDs que me pasaste
                model_el = driver.find_element(By.ID, "ModelName")
                sn_el = driver.find_element(By.ID, "SerialNumber")

                # Usamos .get_attribute("title") porque en tu HTML el dato real está ahí
                data["Model"] = model_el.get_attribute("title") or model_el.text
                data["SN"] = sn_el.get_attribute("title") or sn_el.text
                # print(f"   Identificado: {data['Model']} - {data['SN']}")
                break
            except: continue

        # 4. TRÁFICO WLAN / LAN (Local Network). Un fallo aquí no afecta al PON.
        #    Solo se lee si se va a usar: guardado en CSV o envío con ENVIAR_TRAFICO=1.
        if MODO_SALIDA in ("csv", "ambos") or ENVIAR_TRAFICO:
            try:
                wlan, lan = get_trafico(driver)
            except Exception as e:
                print(f"   Aviso: no se pudo leer el tráfico WLAN/LAN: {str(e)[:60]}")

        if not found:
            print("   Aviso: no se encontró RxPower en la página PON (¿login fallido o sesión ya abierta en el router?)")
        return (data if found else None), wlan, lan

    except Exception as e:
        print(f"Error: {str(e).strip().splitlines()[0][:200] if str(e).strip() else repr(e)}")
        return None, None, None
    finally:
        if driver: driver.quit()

def esperar_hasta_proximo_intervalo(minutos=15):
    """Calcula el tiempo de espera hasta el próximo múltiplo de 'minutos'"""
    ahora = datetime.now(ZONA_HORARIA)

    # Calcular cuántos minutos faltan para el próximo múltiplo
    minutos_restantes = minutos - (ahora.minute % minutos)
    proxima_ejecucion = ahora.replace(second=0, microsecond=0) + timedelta(minutes=minutos_restantes)

    espera = (proxima_ejecucion - ahora).total_seconds()

    # Si la espera es muy corta (p.ej. 1s), saltar al siguiente para evitar bucles infinitos
    if espera < 10:
        proxima_ejecucion += timedelta(minutes=minutos)
        espera = (proxima_ejecucion - ahora).total_seconds()

    print(f"Próxima ejecución programada para: {proxima_ejecucion.strftime('%H:%M:%S')}")
    time.sleep(espera)

def enviar_a_cloud(datos):

    headers = {
        "X-API-KEY": API_KEY,
        "Content-Type": "application/json"
    }

    try:
        response = requests.post(URL_API, json=datos, headers=headers, timeout=10)
        if response.status_code == 201:
            print("   Enviado al cloud correctamente (Protegido).")
        elif response.status_code == 403:
            print("   Error: API KEY rechazada por el servidor.")
        else:
            print(f"   Error en cloud: {response.status_code}")
    except Exception as e:
        print(f"   Fallo al conectar con el cloud: {e}")

# --- CSV (pruebas en local) ---
CAMPOS_PON = ["Fecha", "Model", "SN", "State", "Rx", "Tx", "Volt", "Bias", "Temp"]
CAMPOS_WLAN = ["Fecha", "SN", "id", "Banda", "Nombre", "Switch", "Cifrado", "MAC",
               "PktRx", "PktTx", "BytesRx", "BytesTx", "WLAN24", "WLAN5", "Canal24", "Canal5"]
CAMPOS_WLAN_CLIENTES = ["Fecha", "SN", "Cliente", "SSID", "SSIDNombre", "Nombre", "IPv4", "IPv6", "MAC",
                        "MCS", "RSSI", "TxRate", "RxRate", "Modo", "AnchoBanda", "Ruido", "SNR",
                        "TiempoConexion", "PktRx", "PktTx", "BytesRx", "BytesTx"]
CAMPOS_LAN_CLIENTES = ["Fecha", "SN", "Cliente", "Puerto", "Nombre", "IPv4", "IPv6", "MAC",
                       "PktRx", "PktTx", "BytesRx", "BytesTx"]
CAMPOS_LAN = ["Fecha", "SN", "Puerto", "Estado", "BytesRx", "BytesTx", "PktRx", "PktTx",
              "UniRx", "UniTx", "MultiRx", "MultiTx", "ErrRx", "ErrTx", "DiscRx", "DiscTx"]

def guardar_csv(nombre, campos, filas):
    """Añade filas a DATA_DIR/<nombre>; escribe la cabecera si el fichero es nuevo."""
    os.makedirs(DATA_DIR, exist_ok=True)
    csv_path = os.path.join(DATA_DIR, nombre)
    file_exists = os.path.isfile(csv_path)
    with open(csv_path, "a", newline='', encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=campos, extrasaction="ignore")
        if not file_exists: writer.writeheader()
        writer.writerows(filas)

def guardar_local(pon, wlan, lan):
    guardar_csv("log_onu.csv", CAMPOS_PON, [pon])
    if wlan:   # una fila por SSID
        guardar_csv("log_wlan.csv", CAMPOS_WLAN,
                    [{"Fecha": pon["Fecha"], "SN": pon["SN"], **ssid, **wlan["Basico"]} for ssid in wlan["SSID"]])
    if wlan and wlan.get("Clientes"):   # una fila por cliente conectado
        guardar_csv("log_wlan_clientes.csv", CAMPOS_WLAN_CLIENTES,
                    [{"Fecha": pon["Fecha"], "SN": pon["SN"], **c} for c in wlan["Clientes"]])
    if lan:    # una fila por puerto
        guardar_csv("log_lan.csv", CAMPOS_LAN,
                    [{"Fecha": pon["Fecha"], "SN": pon["SN"], **puerto} for puerto in lan["Puertos"]])
    if lan and lan.get("Clientes"):   # una fila por equipo conectado por cable
        guardar_csv("log_lan_clientes.csv", CAMPOS_LAN_CLIENTES,
                    [{"Fecha": pon["Fecha"], "SN": pon["SN"], **c} for c in lan["Clientes"]])
    print(f"OK: Datos guardados en {DATA_DIR} a las {pon['Fecha']} ({resumen_trafico(wlan, lan)})")

def comprobar_config():
    """Avisa y sale si faltan variables de entorno imprescindibles."""
    errores = []
    if not URL_BASE.startswith(("http://", "https://")):
        errores.append(f"ROUTER_URL no es una URL válida ('{URL_BASE}'). Ej.: ROUTER_URL=http://192.168.1.1")
    if USER == "tu_usuario": errores.append("Falta ROUTER_USER")
    if PASS == "tu_pass": errores.append("Falta ROUTER_PASS")
    if MODO_SALIDA in ("api", "ambos"):
        if not URL_API.startswith(("http://", "https://")): errores.append("Falta URL_API (o usa MODO_SALIDA=csv)")
        if API_KEY == "tu_api_key": errores.append("Falta API_KEY (o usa MODO_SALIDA=csv)")
    if MODO_SALIDA not in ("api", "csv", "ambos"):
        errores.append(f"MODO_SALIDA='{MODO_SALIDA}' no válido: usa api, csv o ambos")
    if errores:
        print("Configuración incompleta:")
        for e in errores: print(f"   - {e}")
        sys.exit(1)

def ejecutar_consulta():
    pon, wlan, lan = get_full_stats()

    if not pon:
        print("Error: No se pudieron obtener datos en este intervalo.")
        return

    if MODO_SALIDA in ("csv", "ambos"):
        guardar_local(pon, wlan, lan)
    if MODO_SALIDA not in ("api", "ambos"):
        return

    enviar_a_cloud(pon)
    print(f"OK: Datos subidos a 'corucosmos.com' a las {pon['Fecha']}")

    # Tráfico: misma Fecha y SN que el registro PON para poder cruzarlos
    base = {"Fecha": pon["Fecha"], "Model": pon["Model"], "SN": pon["SN"]}
    resumen = resumen_trafico(wlan, lan)
    if not ENVIAR_TRAFICO:
        return  # solo PON, como hasta ahora
    if wlan:
        enviar_a_cloud({**base, "Tipo": "wlan", **wlan})
    if lan:
        enviar_a_cloud({**base, "Tipo": "lan", **lan})   # {"Puertos": [...], "Clientes": [...]}
    print(f"   Tráfico enviado ({resumen}).")

if __name__ == "__main__":
    # python onu_get_data.py --once  -> una sola consulta inmediata (para probar)
    comprobar_config()
    if "--once" in sys.argv:
        ejecutar_consulta()
        sys.exit(0)

    print(f"Monitor iniciado. Sincronizando con zona horaria: {ZONA_HORARIA} · Salida: {MODO_SALIDA}")
    while True:
        # Primero esperamos al siguiente múltiplo de 15 (14:00, 14:15...)
        esperar_hasta_proximo_intervalo(15)

        # Ejecutamos el script
        ejecutar_consulta()
