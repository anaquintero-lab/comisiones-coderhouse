#!/usr/bin/env python3
"""
Regenera index.html con todas las comisiones del Back Office de Coderhouse.

Lee las credenciales desde variables de entorno (nunca las escribe en el
HTML resultante):
  - CODERHOUSE_API_URL          (ej: https://api-prod.coderhouse.com/api)
  - CLAUDE_STUDENT_API_KEY       (scope: student-enrollment, platform-staff)
  - CLAUDE_FINANCE_API_KEY       (scope: finance-product)

Uso:
  python3 scripts/actualizar_comisiones.py
"""
import os
import sys
import json
import time
import random
import datetime
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from zoneinfo import ZoneInfo

import requests

API_URL = os.environ["CODERHOUSE_API_URL"].rstrip("/")
STUDENT_KEY = os.environ["CLAUDE_STUDENT_API_KEY"]
FINANCE_KEY = os.environ["CLAUDE_FINANCE_API_KEY"]

TZ = ZoneInfo("America/Argentina/Buenos_Aires")
DAY_NAMES = ["Domingo", "Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado"]
MONTH_NAMES = [
    "", "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre",
]

# La API rechaza limit > 100 (400 Bad Request: "limit must not be greater than 100")
PAGE_SIZE = 100

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE_PATH = os.path.join(REPO_ROOT, "index.template.html")
OUTPUT_PATH = os.path.join(REPO_ROOT, "index.html")


def student_headers():
    return {"x-api-key": STUDENT_KEY}


def finance_headers():
    return {"x-api-key": FINANCE_KEY}


def get_all_cohorts():
    """Pagina GET /student/enrollment/m2m/admin/cohorts hasta traer todo.

    La respuesta tiene la forma {"data": [...], "pagination": {"page",
    "limit", "total", "totalPages", "hasNextPage", "hasPreviousPage"}}.
    """
    cohorts = []
    page = 1
    while True:
        resp = requests.get(
            f"{API_URL}/student/enrollment/m2m/admin/cohorts",
            headers=student_headers(),
            params={"page": page, "limit": PAGE_SIZE},
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()
        items = data.get("data", [])
        cohorts.extend(items)

        pagination = data.get("pagination") or {}
        if not pagination.get("hasNextPage"):
            break
        page += 1
    return cohorts


def _product_title(product):
    """El título vive en localizations[], no en un campo plano."""
    locs = product.get("localizations") or []
    for loc in locs:
        if loc.get("language") == "es" and loc.get("isDefault"):
            return loc.get("title")
    for loc in locs:
        if loc.get("language") == "es":
            return loc.get("title")
    if locs:
        return locs[0].get("title")
    return product.get("title") or product.get("name")


def search_products(product_ids):
    """POST /finance/product/m2m/products/search — confirmado de solo lectura.

    Devuelve directamente una lista de productos (no envuelta en {"data": [...]}).
    """
    product_map = {}
    chunk_size = 50
    ids = list(product_ids)
    for i in range(0, len(ids), chunk_size):
        chunk = ids[i : i + chunk_size]
        resp = requests.post(
            f"{API_URL}/finance/product/m2m/products/search",
            headers=finance_headers(),
            json={"productIds": chunk},
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()
        items = data if isinstance(data, list) else data.get("data", [])
        for p in items:
            pid = p.get("id") or p.get("productId")
            title = _product_title(p)
            if pid is not None and title:
                product_map[pid] = title
    return product_map


def get_professors_for_cohort(cohort_id, max_intentos=5):
    """GET /platform/staff/m2m/admin/assignments/cohort/{id} — devuelve una lista.

    Cada item trae `status`: ACTIVE | CANCELLED | COMPLETED. Solo los ACTIVE
    siguen asignados — CANCELLED es un profesor desasignado ("dado de baja").
    Esto NO filtra por cohortRole (PROFESOR/TUTOR/INSTRUCTOR/SUPLENTE): se
    trae TODO el staff titular con status ACTIVE, sea cual sea su rol.

    IMPORTANTE (bug real encontrado y corregido — comisión 105710 y otras):
    el endpoint de asignaciones de staff devuelve 429 "Too Many Requests"
    con bastante frecuencia (~15-20% de los pedidos, medido en vivo) cuando
    se lo golpea con mucha concurrencia — ver get_all_professors más abajo.
    La versión anterior de esta función no distinguía "falló el pedido"
    (rate limit, timeout, 5xx) de "no hay staff asignado": ambos casos
    devolvían una lista vacía por igual, así que una comisión con staff
    titular real (confirmado contra la API) podía aparecer SIN docentes en
    el tablero solo porque el pedido tuvo la mala suerte de toparse con un
    429 justo esa vez. Acá se reintenta varias veces con backoff creciente
    antes de darse por vencido, y si TODOS los intentos fallan, se devuelve
    un error explícito (ver tercer valor del tuple) en vez de [] — así
    get_all_professors puede avisar en vez de mentir silenciosamente con
    una lista vacía.
    """
    backoff = 0.5
    ultimo_error = None
    for intento in range(max_intentos):
        try:
            resp = requests.get(
                f"{API_URL}/platform/staff/m2m/admin/assignments/cohort/{cohort_id}",
                headers=student_headers(),
                timeout=30,
            )
            # 401/403 es un problema de credenciales (la API key no tiene
            # permiso), NO algo transitorio — reintentar no lo va a arreglar,
            # así que se corta en el acto con el código real en el mensaje
            # en vez de gastar 5 intentos con backoff para nada.
            if resp.status_code in (401, 403):
                return cohort_id, [], f"HTTP {resp.status_code} (sin permiso — revisar la API key)"
            if resp.status_code == 429:
                ultimo_error = f"HTTP 429 Too Many Requests (intento {intento + 1}/{max_intentos})"
                raise requests.exceptions.HTTPError(ultimo_error)
            resp.raise_for_status()
            data = resp.json()
            items = data if isinstance(data, list) else data.get("data", [])
            names = []
            for a in items or []:
                if a.get("status") == "ACTIVE" and a.get("professorName"):
                    names.append(a["professorName"])
            return cohort_id, names, None
        except Exception as e:
            # Para cualquier error que no sea el 429 ya armado arriba (timeout,
            # conexión caída, 5xx, JSON inesperado), se deja el texto real de
            # la excepción — nunca se pasa de largo en silencio.
            ultimo_error = str(e)
            if intento < max_intentos - 1:
                # Backoff exponencial con jitter: un 429 significa que se
                # está pidiendo más rápido de lo que tolera el Back Office,
                # así que cada reintento espera más (no solo "probar de
                # nuevo ya mismo", que dispararía el mismo límite).
                time.sleep(backoff + random.uniform(0, backoff))
                backoff *= 2
    # Se agotaron los reintentos: NUNCA se devuelve [] en silencio acá (eso
    # es indistinguible de "sin staff asignado" y fue exactamente la causa
    # del bug) — se marca el error explícitamente (con el código HTTP real
    # cuando lo hay) para que quede loggeado.
    return cohort_id, [], ultimo_error


def get_all_professors(cohort_ids):
    result = {}
    errores = []
    # Concurrencia moderada (8, antes 32): con 32 pedidos en paralelo contra
    # este endpoint, una fracción grande (~15-20%, medido en vivo) vuelve
    # 429 Too Many Requests — eso es lo que causaba que comisiones con
    # staff titular real (confirmado contra la API, ej. comisión 105710)
    # aparecieran sin docentes en el tablero. Bajar la concurrencia +
    # reintentar con backoff (ver get_professors_for_cohort) evita pisar el
    # límite de la API en la gran mayoría de los casos.
    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = [ex.submit(get_professors_for_cohort, cid) for cid in cohort_ids]
        for fut in as_completed(futures):
            cid, names, err = fut.result()
            result[cid] = names
            if err is not None:
                errores.append((cid, err))
    if errores:
        print(
            f"ADVERTENCIA: no se pudo confirmar el staff de {len(errores)} comisión(es) "
            f"tras reintentar (ver código HTTP real de cada una abajo). Esas filas van a "
            f"quedar con \"profesores\": \"\" en esta corrida aunque SÍ tengan staff "
            f"asignado — revisar manualmente o volver a correr el script. "
            f"IDs de cohort afectados:",
            file=sys.stderr,
        )
        for cid, err in errores[:50]:
            print(f"  - {cid}: {err}", file=sys.stderr)
        if len(errores) > 50:
            print(f"  ... y {len(errores) - 50} más (no se listan todas para no saturar el log)", file=sys.stderr)

    # Resumen explícito pedido por el equipo: cuántas comisiones terminaron
    # con al menos un profesor cargado vs. el total. Esto se imprime
    # SIEMPRE (haya o no errores) para poder confirmar de un vistazo, en
    # cada corrida, que la carga de profesores realmente funcionó — en vez
    # de asumirlo porque el script "no tiró ningún error visible".
    con_profesores = sum(1 for names in result.values() if names)
    print(f"Profesores cargados en {con_profesores} de {len(cohort_ids)} comisiones", file=sys.stderr)
    return result


def get_zoom_end_for_cohort(cohort):
    """Busca la primera clase con Zoom configurado (`providerClassLink` no
    nulo) de la comisión, y devuelve su `scheduledEndAt` (UTC ISO) o None si
    no hay ninguna clase con Zoom configurado todavía.

    GET /education/scheduling/m2m/cohorts/{id}/classes?fromDate=...&toDate=...
    (mismo header que student-enrollment/platform-staff).
    """
    cohort_id = cohort.get("id")
    start_dt = to_arg_dt(cohort.get("startDate"))
    end_dt = to_arg_dt(cohort.get("endDate"))
    if not start_dt:
        return cohort_id, None

    from_date = (start_dt - datetime.timedelta(days=30)).date().isoformat()
    to_date = (end_dt.date() if end_dt else (start_dt + datetime.timedelta(days=180)).date()).isoformat()

    try:
        resp = requests.get(
            f"{API_URL}/education/scheduling/m2m/cohorts/{cohort_id}/classes",
            headers=student_headers(),
            params={"fromDate": from_date, "toDate": to_date},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        items = data if isinstance(data, list) else data.get("data", [])
        con_zoom = [c for c in (items or []) if c.get("providerClassLink")]
        if not con_zoom:
            return cohort_id, None
        con_zoom.sort(key=lambda c: c.get("scheduledStartAt") or "")
        return cohort_id, con_zoom[0].get("scheduledEndAt")
    except Exception:
        return cohort_id, None


def get_all_zoom_ends(cohorts):
    result = {}
    with ThreadPoolExecutor(max_workers=32) as ex:
        futures = [ex.submit(get_zoom_end_for_cohort, c) for c in cohorts]
        for fut in as_completed(futures):
            cid, end_iso = fut.result()
            result[cid] = end_iso
    return result


def to_arg_dt(iso_str):
    if not iso_str:
        return None
    dt = datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    return dt.astimezone(TZ)


def extraer_sold_out(c):
    """Determina si la comisión está marcada Sold Out / Agotado en el Back
    Office, LEYENDO el flag/estado real que ya viene en el payload crudo de
    la cohorte (`c`, tal cual lo devuelve GET /student/enrollment/m2m/admin/
    cohorts) — NUNCA calculándolo por cupo vs. inscriptos: una comisión
    puede estar marcada Sold Out con 1-2 inscriptos sobre 150 (a pedido
    explícito). Esto encaja con que el Back Office expone endpoints propios
    para marcar/desmarcar este estado (POST y DELETE .../cohorts/{id}/
    sold-out — ver managing-cohorts), lo que confirma que es un flag
    separado del cupo, no derivado de currentStudents/maxStudents.

    NOTA (nov/2026, a pedido explícito — vigésima vuelta de ajuste): en
    este repo no hay ningún payload crudo cacheado de esa API para
    confirmar el nombre EXACTO de ese campo — el único JSON cacheado
    (comisiones_coderhouse.json) ya es el dataset final mapeado por esta
    misma función, sin los campos originales de la API. Por eso se
    revisan, en orden, todas las variantes de nombre más probables (la
    primera que EXISTA en el payload gana, sea cual sea su valor, incluido
    False/0) en vez de asumir una sola. Candidatos, de más a menos
    probable:
      - isSoldOut / soldOut (booleano camelCase — el estilo que ya usa
        esta misma API en el resto de los campos de cohorte:
        commissionNumber, maxStudents, currentStudents, weekDays)
      - sold_out / is_sold_out (booleano snake_case, por si acaso)
      - inscriptionsEnabled / inscriptions_enabled (booleano INVERTIDO:
        False ahí significa Sold Out)
      - soldOutStatus / saleStatus (string "SOLD_OUT"/"AGOTADO"/"Sold Out")
      - status (por si el Back Office llegara a reusar el mismo campo de
        estado de la comisión para marcar Sold Out, en vez de uno aparte)
    En la próxima corrida contra la API real, el campo que de verdad exista
    queda confirmado solo (ver el primer `if campo in c` que matchee); si
    ninguno de estos nombres existiera, la función devuelve False sin
    romper nada — nunca se inventa un Sold Out que la API no confirmó.
    """
    for campo in ("isSoldOut", "soldOut", "sold_out", "is_sold_out"):
        if campo in c:
            return bool(c.get(campo))
    for campo in ("inscriptionsEnabled", "inscriptions_enabled"):
        if campo in c:
            return c.get(campo) is False
    for campo in ("soldOutStatus", "saleStatus"):
        valor = str(c.get(campo) or "").strip().upper()
        if valor in ("SOLD_OUT", "AGOTADO", "SOLD OUT"):
            return True
    estado_texto = str(c.get("status") or "").strip().upper()
    if estado_texto in ("SOLD_OUT", "AGOTADO"):
        return True
    return False


def build_rows(cohorts, product_map, professors_map, zoom_ends_map):
    """Arma UNA fila por cada comisión que trajo la API, sin excepción.

    No hay ningún filtro por `status` acá ni en `get_all_cohorts`: se
    procesan TODAS las comisiones devueltas por el Back Office, sea cual
    sea su estado (NOT_STARTED, IN_PROGRESS, COMPLETED o CANCELLED). El
    campo `estado` de cada fila sale siempre de `c.get("status")`, es
    decir, del valor que la API tiene en ESTE momento — si una comisión
    pasó a CANCELLED desde la última corrida, esta fila ya la refleja así.

    Lo mismo vale para `fecha_inicio`, `fecha_fin` y `horario`: cada
    corrida reconstruye el archivo entero desde cero a partir de la
    respuesta fresca de la API (no hay merge con un JSON/HTML anterior ni
    caché intermedia), así que una postergación o cambio de cursada en el
    Back Office siempre se refleja en la próxima actualización.

    Que una comisión no tenga profesores ACTIVOS asignados (o directamente
    ninguno) nunca la excluye: `professors_map.get(cohort_id, [])` cae a
    una lista vacía y la fila se arma igual, con "profesores": "".

    `sold_out` (nov/2026, a pedido explícito — vigésima vuelta de ajuste):
    ver extraer_sold_out — se lee directo del payload crudo de la cohorte,
    nunca se calcula por cupo_max/inscriptos.
    """
    rows = []
    for c in cohorts:
        cohort_id = c.get("id")
        product_id = c.get("productId")
        curso = product_map.get(product_id) or c.get("name", "—")

        start_dt = to_arg_dt(c.get("startDate"))
        end_dt = to_arg_dt(c.get("endDate"))

        week_days = c.get("weekDays") or []
        dias = ", ".join(DAY_NAMES[d] for d in week_days if 0 <= d <= 6)

        # La hora de INICIO sale siempre de startDate (Back Office, dato
        # fresco de esta corrida). La de FIN sale de la primera clase con
        # Zoom configurado si existe (scheduledEndAt); si no hay ninguna,
        # fallback a startDate + minutesPerClass (comportamiento anterior).
        hora_inicio = start_dt.strftime("%H:%M") if start_dt else ""
        zoom_end_iso = zoom_ends_map.get(cohort_id)
        fin_dt = to_arg_dt(zoom_end_iso) if zoom_end_iso else None
        if not fin_dt and start_dt:
            minutos = c.get("minutesPerClass") or 0
            if minutos:
                fin_dt = start_dt + datetime.timedelta(minutes=minutos)
        hora_fin = fin_dt.strftime("%H:%M") if fin_dt else ""
        horario = f"{hora_inicio} a {hora_fin}" if hora_inicio and hora_fin else hora_inicio

        mes = f"{MONTH_NAMES[start_dt.month]} {start_dt.year}" if start_dt else ""

        rows.append({
            "curso": curso,
            "comision": c.get("commissionNumber", cohort_id),
            "dia": dias,
            "horario": horario,
            "hora_inicio": hora_inicio,
            "mes": mes,
            # fecha_inicio/fecha_fin: siempre el startDate/endDate ACTUAL
            # de la API, nunca un valor arrastrado de una corrida previa.
            "fecha_inicio": start_dt.strftime("%d/%m/%Y") if start_dt else "",
            "fecha_fin": end_dt.strftime("%d/%m/%Y") if end_dt else "",
            # estado: siempre el status ACTUAL de la API (incluye CANCELLED).
            "estado": c.get("status", ""),
            "modalidad": c.get("modality", ""),
            "pais": c.get("country", ""),
            "inscriptos": c.get("currentStudents", 0),
            "cupo_max": c.get("maxStudents", 0),
            # sold_out: SIEMPRE el flag/estado real que ya viene en el
            # payload de la cohorte (ver extraer_sold_out) — jamás cupo vs.
            # inscriptos (a pedido explícito, vigésima vuelta de ajuste).
            "sold_out": extraer_sold_out(c),
            "profesores": ", ".join(professors_map.get(cohort_id, [])),
        })

    rows.sort(key=lambda r: (r["fecha_inicio"] or "", r["hora_inicio"] or ""))

    # Chequeo de integridad: tiene que haber exactamente una fila por
    # comisión traída de la API. Si esto alguna vez no se cumple, es señal
    # de que algo empezó a filtrar comisiones silenciosamente.
    assert len(rows) == len(cohorts), (
        f"Se armaron {len(rows)} filas pero la API trajo {len(cohorts)} "
        "comisiones — alguna se perdió en el camino."
    )

    return rows


def render_html(rows, precios):
    with open(TEMPLATE_PATH, encoding="utf-8") as f:
        template = f.read()

    data_json = json.dumps(rows, ensure_ascii=False)
    precios_json = json.dumps(precios, ensure_ascii=False)
    today = datetime.datetime.now(TZ).strftime("%d/%m/%Y %H:%M")

    html = template.replace(
        "window.__COMISIONES_DATA__ = [];",
        f"window.__COMISIONES_DATA__ = {data_json};",
    )
    html = html.replace(
        "window.__PRECIOS_DATA__ = [];",
        f"window.__PRECIOS_DATA__ = {precios_json};",
    )
    html = html.replace(
        "Instantánea estática — no se actualiza sola.",
        f"Datos actualizados automáticamente el {today} (hora Argentina).",
    )
    return html


# ---------------------------------------------------------------------------
# Calculadora de precios: scraping de precios públicos de coderhouse.com
#
# No existe ningún precio real cargado en el módulo de pricing del API de
# Coderhouse (se probó en ~175 productos distintos, incluidas las 5
# materias de Python, y siempre devuelve price=null; /regions y
# /regions/countries también vuelven vacíos). Los precios públicos SÍ están
# en coderhouse.com: cada página de curso/carrera trae, para cada país, un
# bloque "Tachado" (precio de lista) y "Total" (precio final con el
# descuento vigente). Un mismo curso tiene una sola página pública aunque
# en el Back Office esté partido en varias materias/comisiones con nombres
# distintos (ej. "AI Engineering (V2) Diplomatura" y "AI Engineering" son
# la misma página pública "Curso de AI Engineering").
# ---------------------------------------------------------------------------

PRECIOS_SITEMAP_URL = "https://www.coderhouse.com/sitemap_es-AR.xml"

# País -> prefijo de locale en la URL. None = página sin prefijo (precio
# genérico "resto del mundo" en USD, que es el que efectivamente se le
# muestra a Estados Unidos y Venezuela).
PRECIOS_COUNTRY_PREFIX = {
    "AR": "ar", "UY": "uy", "CL": "cl", "CO": "co", "ES": "es",
    "MX": "mx", "PE": "pe", "US": None, "VE": None,
}

PRECIOS_AMOUNT_RE = __import__("re").compile(
    r'[\$€]\s*([\d.,]+)\s*([A-Z]{3})|S/\.\s*([\d.,]+)\s*([A-Z]{3})'
)

# CORREGIDO (dic/2026, a pedido explícito): usado por _precios_extraer_final
# para ubicar el precio final dentro del HTML real y no dentro de los datos
# de hidratación de React (ver el docstring de esa función para el detalle
# completo de por qué el patrón exige el monto pegado, sin coma/comillas de
# JSON de por medio).
PRECIOS_FINAL_RE = __import__("re").compile(
    r'Precio final:\s*(?:<!--\s*-->)?\s*'
    r'(?P<monto>[\$€]\s*[\d.,]+\s*[A-Z]{3}|S/\.\s*[\d.,]+\s*[A-Z]{3})'
)

# Nombres de curso del Back Office que son B2B/demo/internos y nunca van a
# tener una página pública de precios en coderhouse.com.
PRECIOS_PALABRAS_NO_PUBLICAS = (
    "demo", "prueba", "b2b", "test", "adidas", "fenicio", "coresa",
    "dasa", "|", "interno", "staff", "capacitacion interna",
)

PRECIOS_STOPWORDS = {
    "de", "la", "el", "los", "las", "y", "a", "en", "para", "con", "del",
    "al", "un", "una", "online", "curso", "cursos", "carrera", "diplomatura",
    "diplomaturas", "v1", "v2", "v3", "en", "b2b", "coderhouse", "ch",
}


def _precios_normalizar(texto):
    import re
    import unicodedata
    texto = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode("ascii")
    texto = texto.lower()
    texto = re.sub(r"\(demo\)|\(diplomatura\)|\(diplotamtura\)|\(v\d+\)|\(en\)", " ", texto)
    texto = re.sub(r"[^a-z0-9]+", " ", texto)
    tokens = [t for t in texto.split() if t and t not in PRECIOS_STOPWORDS]
    return set(tokens)


def _precios_es_curso_publico(nombre):
    bajo = (nombre or "").lower()
    return not any(p in bajo for p in PRECIOS_PALABRAS_NO_PUBLICAS)


def _precios_descubrir_urls_catalogo():
    """Lee el sitemap de Argentina y devuelve los paths /cursos/slug y
    /carreras/slug (sin prefijo de país) que son páginas de producto reales."""
    import re
    resp = requests.get(PRECIOS_SITEMAP_URL, timeout=30)
    resp.raise_for_status()
    locs = re.findall(r"<loc>([^<]+)</loc>", resp.text)
    paths = []
    for loc in locs:
        m = re.match(r"https://www\.coderhouse\.com/ar/(cursos|carreras)/([^/]+)/?$", loc)
        if m:
            paths.append(f"{m.group(1)}/{m.group(2)}")
    return sorted(set(paths))


def _precios_parsear_monto(texto):
    """Busca un monto con moneda (ej. '$222.200 ARS', 'S/. 1.210 PEN') en
    un fragmento de texto y lo devuelve como (entero_sin_separadores,
    código_de_moneda)."""
    am = PRECIOS_AMOUNT_RE.search(texto)
    if not am:
        return None
    if am.group(1):
        monto_str, moneda = am.group(1), am.group(2)
    else:
        monto_str, moneda = am.group(3), am.group(4)
    try:
        return int(monto_str.replace(".", "").replace(",", "")), moneda
    except ValueError:
        return None


def _precios_extraer_final(html):
    """Extrae el precio FINAL (con el descuento vigente ya aplicado, o el
    único precio si no hay descuento) buscando el texto literal 'Precio
    final:' seguido del monto.

    CORREGIDO (dic/2026, a pedido explícito): coderhouse.com cambió de
    diseño/framework y ya no marca el precio con
    data-framer-name="Tachado"/"Total" (eso es lo que dejó el scrape en 0
    cursos el 21/12/2026 — ver _precios_diagnosticar_catalogo_vacio). En
    el HTML actual, el precio final viene así:
        <span>Precio final: <!-- -->$155.540 ARS</span>
    Ese comentario HTML "<!-- -->" es algo que Next.js intercala entre
    nodos de texto adyacentes al renderizar en el servidor, y es
    justamente lo que permite distinguir esta ocurrencia REAL de otras 2 o
    3 que aparecen en el mismo HTML como texto plano dentro de los datos
    de hidratación de React (los <script>self.__next_f.push(...)</script>
    que arma Next.js para hidratar la página en el navegador): ahí el
    mismo texto "Precio final: " también aparece, pero seguido de una
    coma y comillas de JSON en vez de pegado al monto, así que el regex
    de abajo (que exige el monto inmediatamente después, con a lo sumo ese
    comentario HTML de por medio) no matchea esas otras ocurrencias."""
    m = PRECIOS_FINAL_RE.search(html)
    if not m:
        return None
    return _precios_parsear_monto(m.group("monto"))


def _precios_extraer_tachado(html):
    """Extrae el precio DE LISTA (tachado, antes del descuento) desde la
    etiqueta semántica <del>...</del>, que es como coderhouse.com marca
    hoy un precio tachado (reemplaza al viejo
    data-framer-name="Tachado"). Si la página no tiene ningún <del>, es
    porque no hay descuento vigente para ese curso/país en este momento;
    _precios_scrapear_curso usa el precio final también como precio de
    lista en ese caso, en vez de descartar el país entero."""
    import re
    m = re.search(r"<del>(.*?)</del>", html, re.DOTALL)
    if not m:
        return None
    return _precios_parsear_monto(m.group(1))


def _precios_extraer_titulo(html):
    import re
    m = re.search(r"<title[^>]*>([^<|]+)", html, re.IGNORECASE)
    return m.group(1).strip() if m else None


def _precios_fetch_pagina(path, prefix, intentos=3):
    """Trae una página pública de coderhouse.com. Reintenta ante fallas
    transitorias de red (timeout, 5xx, conexión cortada) con una pequeña
    espera creciente entre intentos, igual que scraper_precios_web.py: una
    página que falla por un hipo momentáneo de un solo país no debería
    dejar a ese curso sin precio para ese país en la Calculadora."""
    import time
    url = f"https://www.coderhouse.com/{prefix}/{path}" if prefix else f"https://www.coderhouse.com/{path}"
    ultimo_error = None
    for intento in range(1, intentos + 1):
        try:
            resp = requests.get(url, timeout=25, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            # coderhouse.com no declara charset en el header Content-Type, así
            # que requests adivina mal la codificación por defecto; la página
            # es UTF-8 (tiene <meta charset="utf-8">), forzarlo evita que los
            # acentos salgan mal (ej. "Administración" -> "AdministraciÃ³n").
            resp.encoding = "utf-8"
            return resp.text
        except Exception as e:
            ultimo_error = e
            if intento < intentos:
                time.sleep(1.5 * intento)
    print(f"  aviso: no se pudo traer {url} tras {intentos} intentos: {ultimo_error}", file=sys.stderr)
    return ""


def _precios_scrapear_curso(path):
    cache = {}
    titulo = None
    precios_por_pais = {}
    for pais, prefix in PRECIOS_COUNTRY_PREFIX.items():
        if prefix not in cache:
            cache[prefix] = _precios_fetch_pagina(path, prefix)
        html = cache[prefix]
        if not html:
            continue
        if titulo is None:
            titulo = _precios_extraer_titulo(html)
        final_par = _precios_extraer_final(html)
        if not final_par:
            continue
        tachado_par = _precios_extraer_tachado(html)
        # CORREGIDO (dic/2026, a pedido explícito — nueva estructura de
        # coderhouse.com): si no hay <del> (precio tachado), es porque no
        # hay descuento vigente para este curso/país en este momento; en
        # vez de descartar el país entero (como pasaba antes, cuando
        # faltaba cualquiera de los dos precios), se usa el precio final
        # también como precio de lista, con 0% de descuento.
        lista, moneda1 = tachado_par if tachado_par else final_par
        final, moneda2 = final_par
        moneda = moneda1 or moneda2
        if lista <= 0:
            continue
        descuento_pct = round((1 - final / lista) * 100) if lista else 0
        precios_por_pais[pais] = {
            "list": lista, "final": final, "currency": moneda, "discount_pct": descuento_pct,
        }
    return titulo, precios_por_pais


def _precios_es_pagina_de_curso(titulo, path):
    """Igual que en scripts/scraper_precios_web.py: descarta explícitamente
    cualquier página cuyo <title> sea inconfundiblemente de una carrera
    ("Carrera de …"), por más que la URL ya haya pasado el filtro de
    "cursos/" al leer el sitemap. Esto es intencionalmente solo por
    tipo/ruta de producto — NUNCA por el nombre del curso: un curso suelto
    puede (y debe) llamarse igual que una carrera (ej. "AI Automation",
    "Diseño UX/UI") y mostrar su propio precio individual sin problema."""
    if not titulo:
        return False
    titulo_norm = titulo.strip().lower()
    if titulo_norm.startswith("carrera de") or titulo_norm.startswith("carrera "):
        print(
            f"  aviso: {path} descartado — el título de la página es de una CARRERA "
            f"(\"{titulo.strip()}\"), no de un curso individual",
            file=sys.stderr,
        )
        return False
    return True


def scrape_catalogo_precios():
    """Trae precio de lista + final por país para cada CURSO individual
    público de coderhouse.com. Devuelve {path: {"titulo", "tipo", "precios"}},
    con "tipo" siempre "curso".

    IMPORTANTE: antes esta función también scrapeaba las páginas de
    /carreras/ y les ponía tipo="carrera", pero nada más adelante en el
    archivo (ni acá ni en construir_precios_data) filtraba ese tipo antes
    de mostrarlo en la Calculadora — por eso una carrera con el mismo
    nombre que uno de sus cursos (ej. "AI Automation", "Diseño UX/UI")
    terminaba mostrando el precio de la carrera completa, y volvía a
    aparecer en cada corrida de "Actualizar comisiones" sin importar cuántas
    veces se limpiara el archivo a mano. Ahora, igual que en
    scripts/scraper_precios_web.py, esta función solo trae páginas de
    "cursos/": las de "carreras/" ni se scrapean."""
    paths = [p for p in _precios_descubrir_urls_catalogo() if p.startswith("cursos/")]
    # CORREGIDO (dic/2026, a pedido explícito — diagnóstico): print siempre
    # presente (no solo cuando algo falla) con cuántos paths "cursos/" trajo
    # el sitemap. Si coderhouse.com cambia la estructura de URLs o del
    # sitemap, esto se ve en el log de la corrida ANTES de llegar al
    # síntoma final (0 cursos matcheados), en vez de tener que adivinar en
    # qué paso se cortó.
    print(f"  sitemap: {len(paths)} páginas 'cursos/' encontradas", file=sys.stderr)
    catalogo = {}
    sin_titulo = 0
    sin_precios = 0
    descartados_carrera = 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(_precios_scrapear_curso, p): p for p in paths}
        for fut in as_completed(futs):
            path = futs[fut]
            try:
                titulo, precios = fut.result()
            except Exception as e:
                print(f"  aviso: fallo scrapeando {path}: {e}", file=sys.stderr)
                continue
            if not titulo:
                sin_titulo += 1
                continue
            if not precios:
                sin_precios += 1
                continue
            if not _precios_es_pagina_de_curso(titulo, path):
                descartados_carrera += 1
                continue
            titulo_limpio = titulo.replace("Curso de ", "").replace("Carrera de ", "").strip()
            catalogo[path] = {"titulo": titulo_limpio, "tipo": "curso", "precios": precios}

    # CORREGIDO (dic/2026, a pedido explícito — diagnóstico): desglose
    # siempre presente de qué pasó con cada página que SÍ se bajó pero no
    # terminó en el catálogo. Esto separa, sin ambigüedad, los tres motivos
    # posibles de que una página no aporte precio:
    #   - sin_titulo: no se pudo extraer <title> (la página no cargó bien,
    #     o el <title> cambió de formato).
    #   - sin_precios: se extrajo título pero NINGÚN país devolvió "Tachado"
    #     Y "Total" — el indicio más fuerte de que coderhouse.com cambió el
    #     atributo/estructura que marca el precio de lista y el final
    #     (ver _precios_extraer_par, que busca data-framer-name="Tachado"
    #     y data-framer-name="Total").
    #   - descartados_carrera: la página es de una carrera, se descarta a
    #     propósito (ver _precios_es_pagina_de_curso) — esperable, no es un
    #     síntoma de nada roto.
    print(
        f"  scrape de precios: {len(paths)} páginas intentadas, {len(catalogo)} con precio "
        f"extraído, {sin_titulo} sin <title>, {sin_precios} con título pero sin 'Tachado'/'Total' "
        f"en ningún país, {descartados_carrera} descartadas por ser de carrera",
        file=sys.stderr,
    )

    # Log de cobertura: igual que en scripts/scraper_precios_web.py, un
    # curso con menos países que el total esperado tuvo alguna página de
    # locale que no se pudo traer en esta corrida puntual (ver
    # fusionar_con_precios_publicados más abajo, que evita que este hueco
    # borre un precio de país ya publicado).
    total_paises = len(PRECIOS_COUNTRY_PREFIX)
    incompletos = sorted(
        (info["titulo"], path, sorted(set(PRECIOS_COUNTRY_PREFIX) - set(info["precios"])))
        for path, info in catalogo.items()
        if len(info["precios"]) < total_paises
    )
    if incompletos:
        print(
            f"  aviso: {len(incompletos)} cursos quedaron con cobertura de país incompleta en este scrape:",
            file=sys.stderr,
        )
        for titulo, path, faltantes in incompletos:
            print(f"    - {titulo} ({path}): faltan {', '.join(faltantes)}", file=sys.stderr)

    return catalogo


def _precios_diagnosticar_catalogo_vacio():
    """CORREGIDO (dic/2026, a pedido explícito): se llama SOLO cuando el
    scrape de precios terminó en 0 cursos matcheados, para dejar en el log
    de ESA MISMA corrida pistas concretas de en qué paso se cortó, en vez
    de tener que adivinar. No se llama en una corrida normal (son requests
    extra que no hacen falta si todo viene bien). Chequea, en orden, los
    tres puntos de falla más probables:
      1. El sitemap: ¿sigue trayendo URLs con "/cursos/" o "/carreras/" en
         el path, o cambió la estructura de URLs del sitio?
      2. Una página de curso conocida y estable ("ar/cursos/python"): ¿se
         puede traer? ¿cuánto trae? ¿tiene pinta de ser HTML con el
         contenido ya adentro, o de ser un shell vacío que arma todo con
         JS en el navegador (en cuyo caso este scraper, que solo lee el
         HTML crudo, nunca va a poder leer el precio sin importar qué
         selector use)?
      3. Los atributos que marca _precios_extraer_par(): ¿sigue existiendo
         "data-framer-name" en el HTML? ¿siguen existiendo las etiquetas
         "Tachado" y "Total" ahí adentro?
    """
    import re
    print("  --- diagnóstico: por qué el scrape de precios dio 0 resultados ---", file=sys.stderr)

    try:
        resp = requests.get(PRECIOS_SITEMAP_URL, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        texto = resp.text
        locs = re.findall(r"<loc>([^<]+)</loc>", texto)
        cursos_carreras = [l for l in locs if "/cursos/" in l or "/carreras/" in l]
        print(f"    sitemap ({PRECIOS_SITEMAP_URL}): {len(locs)} <loc> en total", file=sys.stderr)
        print(f"    sitemap: {len(cursos_carreras)} con '/cursos/' o '/carreras/' en el path", file=sys.stderr)
        if locs:
            print(f"    sitemap: primeras 5 URLs tal cual vienen: {locs[:5]}", file=sys.stderr)
        if cursos_carreras:
            print(f"    sitemap: primeras 5 URLs de curso/carrera: {cursos_carreras[:5]}", file=sys.stderr)
        else:
            print(
                "    sitemap: NINGUNA URL con '/cursos/' ni '/carreras/' en el path — la "
                "estructura de URLs del sitio o del sitemap cambió (revisar "
                "_precios_descubrir_urls_catalogo)",
                file=sys.stderr,
            )
    except Exception as e:
        print(f"    sitemap: no se pudo traer/parsear ({e})", file=sys.stderr)

    try:
        # "ai-automation-avanzado" en vez de "python": a pedido explícito,
        # porque esta página mostraba a la fecha del diagnóstico un
        # descuento vigente ("30% OFF" + "Precio final: ..."), así que es
        # mejor candidata que "python" (sin garantía de tener descuento
        # ahora) para efectivamente encontrar y volcar el markup nuevo.
        html = _precios_fetch_pagina("cursos/ai-automation-avanzado", "ar", intentos=1)
        if not html:
            print(
                "    página de prueba (ar/cursos/ai-automation-avanzado): no se pudo traer "
                "(ver el aviso de arriba de _precios_fetch_pagina)",
                file=sys.stderr,
            )
        else:
            print(f"    página de prueba (ar/cursos/ai-automation-avanzado): {len(html)} caracteres traídos", file=sys.stderr)
            titulo = _precios_extraer_titulo(html)
            print(f"    <title> extraído: {titulo!r}", file=sys.stderr)
            print(f"    contiene la cadena 'data-framer-name': {'data-framer-name' in html}", file=sys.stderr)
            print(f"    contiene la cadena 'Tachado': {'Tachado' in html}", file=sys.stderr)
            print(f"    contiene la cadena 'Total': {'Total' in html}", file=sys.stderr)
            if "data-framer-name" not in html:
                print(
                    "    -> el sitio ya no usa 'data-framer-name' en esta página: probablemente "
                    "coderhouse.com migró de framework/diseño y _precios_extraer_par() quedó "
                    "buscando un atributo que ya no existe",
                    file=sys.stderr,
                )
            elif "Tachado" not in html or "Total" not in html:
                print(
                    "    -> 'data-framer-name' sigue existiendo pero la etiqueta 'Tachado' y/o "
                    "'Total' cambió de nombre — hay que actualizar el `label` que usa "
                    "_precios_extraer_par()",
                    file=sys.stderr,
                )

            # CORREGIDO (dic/2026, a pedido explícito): además de detectar
            # QUE cambió el markup, volcar el markup CRUDO de verdad al log
            # (en vez de conjeturar desde texto ya renderizado/copiado a
            # mano), para poder escribir el regex nuevo con el HTML real en
            # la mano y no a ciegas.
            def _volcar_contexto(etiqueta, pattern, max_ocurrencias=3, radio=250):
                ocurrencias = list(re.finditer(pattern, html))
                print(f"    '{etiqueta}': {len(ocurrencias)} ocurrencia(s) en el HTML", file=sys.stderr)
                for i, m in enumerate(ocurrencias[:max_ocurrencias]):
                    ini, fin = max(0, m.start() - radio), min(len(html), m.end() + radio)
                    fragmento = html[ini:fin].replace("\n", "\\n")
                    print(f"      [{etiqueta} #{i+1}] ...{fragmento}...", file=sys.stderr)

            _volcar_contexto("Precio final", r"Precio final")
            _volcar_contexto("OFF (descuento)", r"\d+%\s*OFF")
            _volcar_contexto("monto con $ (ej. $222.200)", r"\$\s?[\d.,]+")

            for marcador in ("__NEXT_DATA__", "__NUXT__", "application/json", "application/ld+json"):
                if marcador in html:
                    idx = html.find(marcador)
                    ini, fin = max(0, idx - 100), min(len(html), idx + 1500)
                    print(
                        f"    encontrado posible JSON embebido con marcador '{marcador}' en la "
                        f"posición {idx}; primeros ~1500 caracteres desde ahí:",
                        file=sys.stderr,
                    )
                    print(f"      {html[ini:fin]}", file=sys.stderr)
                else:
                    print(f"    marcador '{marcador}': no encontrado", file=sys.stderr)
    except Exception as e:
        print(f"    página de prueba: error inesperado ({e})", file=sys.stderr)

    print("  --- fin del diagnóstico ---", file=sys.stderr)


def leer_precios_publicados():
    """Lee el window.__PRECIOS_DATA__ que YA está publicado en
    index.html (si el archivo existe y tiene datos), indexado por id. Esto
    es lo que permite a fusionar_con_precios_publicados() rellenar, país
    por país, cualquier hueco puntual del scrape de hoy en vez de dejar
    ese país sin precio en la Calculadora. Nunca aborta la corrida: si el
    archivo no existe todavía (primera vez) o no se puede parsear, devuelve
    un diccionario vacío y la corrida sigue usando solo los datos frescos
    de hoy, como hacía antes."""
    if not os.path.exists(OUTPUT_PATH):
        return {}
    try:
        with open(OUTPUT_PATH, encoding="utf-8") as f:
            html = f.read()
        import re
        m = re.search(r"window\.__PRECIOS_DATA__\s*=\s*(\[.*?\]);", html, re.DOTALL)
        if not m:
            return {}
        publicados = json.loads(m.group(1))
        return {c["id"]: c for c in publicados if c.get("id")}
    except Exception as e:
        print(f"  aviso: no se pudo leer el index.html publicado para fusionar precios ({e}); se usa solo lo de hoy", file=sys.stderr)
        return {}


def fusionar_con_precios_publicados(precios_data):
    """Combina, PAÍS POR PAÍS, el precios_data recién armado con lo que ya
    está publicado en index.html: el país fresco de hoy pisa al publicado
    cuando está disponible, y el publicado se conserva solo para los
    países puntuales que faltaron en el scrape de hoy (en vez de
    desaparecer y mostrar "No disponible" en la Calculadora). A diferencia
    de scripts/scraper_precios_web.py (que refresca incrementalmente el
    index.html ya publicado), este script arma precios_data desde cero en
    cada corrida a partir del catálogo scrapeado hoy — por eso este merge
    es necesario acá también: sin él, un hueco de un solo país en una sola
    corrida de "Actualizar comisiones" bastaba para borrar ese precio."""
    publicados = leer_precios_publicados()
    if not publicados:
        return precios_data
    conservados = 0
    fusionado = []
    for curso in precios_data:
        anterior = publicados.get(curso["id"])
        if anterior and anterior.get("precios"):
            precios_ayer = anterior["precios"]
            precios_hoy = curso["precios"]
            faltantes_hoy = set(precios_ayer) - set(precios_hoy)
            if faltantes_hoy:
                conservados += len(faltantes_hoy)
                print(
                    f"  aviso: {curso['titulo']} ({curso['id']}) no trajo precio hoy para "
                    f"{', '.join(sorted(faltantes_hoy))} — se conserva el valor publicado anteriormente "
                    "para esos países en vez de mostrar \"No disponible\".",
                    file=sys.stderr,
                )
            curso = {**curso, "precios": {**precios_ayer, **precios_hoy}}
        fusionado.append(curso)
    if conservados:
        print(f"  {conservados} precios de país puntuales conservados de lo ya publicado por no haberse podido traer hoy", file=sys.stderr)
    return fusionado


def construir_precios_data(rows, catalogo):
    """Matchea los nombres de curso del Back Office contra el catálogo
    público scrapeado y arma la lista final para la calculadora. Un curso
    que no matchea con score >= 0.8 queda afuera (mejor no mostrar precio
    que mostrar uno incorrecto)."""
    nombres_curso = sorted({r["curso"] for r in rows if _precios_es_curso_publico(r["curso"])})

    catalogo_tokens = {}
    for path, info in catalogo.items():
        tokens = _precios_normalizar(info["titulo"]) | _precios_normalizar(path.split("/")[-1].replace("-", " "))
        catalogo_tokens[path] = tokens

    paths_usados = set()
    for nombre in nombres_curso:
        ctoks = _precios_normalizar(nombre)
        if not ctoks:
            continue
        mejor_path, mejor_score, mejor_cercania = None, 0, 0
        for path, tokens in catalogo_tokens.items():
            overlap = ctoks & tokens
            if not overlap:
                continue
            score = len(overlap) / len(ctoks)
            # Desempate determinístico entre cursos de la misma familia con
            # el mismo score (ej. "AI Automation" vs "AI Automation
            # Avanzado" para el nombre de Back Office "AI Automation"):
            # cercania castiga al catálogo que trae tokens de más (como
            # "avanzado"), así el curso base nunca termina matcheado al
            # avanzado (ni viceversa) por una carrera de hilos que llega
            # primero.
            cercania = len(overlap) / len(tokens | ctoks)
            if score > mejor_score or (score == mejor_score and cercania > mejor_cercania):
                mejor_score, mejor_cercania, mejor_path = score, cercania, path
        if mejor_path and mejor_score >= 0.8:
            paths_usados.add(mejor_path)

    precios_data = []
    for path in sorted(paths_usados, key=lambda p: catalogo[p]["titulo"]):
        info = catalogo[path]
        if info["tipo"] == "carrera":
            # Última barrera: nunca debería llegar hasta acá una carrera
            # (scrape_catalogo_precios ya las descarta por URL/tipo, no por
            # nombre), pero si alguna vez vuelve a colarse una, se corta
            # acá antes de mostrarla.
            continue
        precios_data.append({
            "id": path.split("/")[-1],
            "titulo": info["titulo"],
            "tipo": info["tipo"],
            "precios": info["precios"],
        })
    return precios_data


def main():
    print("Trayendo comisiones...", file=sys.stderr)
    cohorts = get_all_cohorts()
    print(f"  {len(cohorts)} comisiones encontradas", file=sys.stderr)

    product_ids = {c.get("productId") for c in cohorts if c.get("productId") is not None}
    print(f"Buscando {len(product_ids)} productos...", file=sys.stderr)
    product_map = search_products(product_ids)

    cohort_ids = [c.get("id") for c in cohorts]
    print("Buscando profesores asignados...", file=sys.stderr)
    professors_map = get_all_professors(cohort_ids)

    print("Buscando clases con Zoom configurado...", file=sys.stderr)
    zoom_ends_map = get_all_zoom_ends(cohorts)

    rows = build_rows(cohorts, product_map, professors_map, zoom_ends_map)

    # Desglose por estado para verificar en el log de cada corrida que
    # ninguna comisión (ni las CANCELLED) se está perdiendo en el camino.
    conteo_estados = Counter(r["estado"] or "(sin estado)" for r in rows)
    print("Comisiones por estado en esta corrida:", file=sys.stderr)
    for estado, cantidad in sorted(conteo_estados.items()):
        print(f"  {estado}: {cantidad}", file=sys.stderr)

    print("Scrapeando precios públicos de coderhouse.com...", file=sys.stderr)
    try:
        catalogo_precios = scrape_catalogo_precios()
        precios_data = construir_precios_data(rows, catalogo_precios)
        if not precios_data:
            # CORREGIDO (dic/2026, a pedido explícito): el except de más
            # abajo solo protegía el caso en que scrape_catalogo_precios()
            # o construir_precios_data() tiraban una excepción (sitio
            # caído, cambio de HTML que rompe el parseo, etc.). Pero el
            # 21/12/2026 pasó algo distinto: ninguna de las dos funciones
            # explotó, simplemente construir_precios_data() devolvió una
            # lista vacía (0 cursos matcheados ese día). Como no hubo
            # excepción, el rescate de fusionar_con_precios_publicados()
            # nunca entraba en juego de verdad: esa función, al recibir una
            # lista YA vacía, no tiene nada que fusionar y devuelve []
            # igual (su "for curso in precios_data" simplemente no itera).
            # Esa lista vacía terminaba guardándose en index.html tal cual,
            # borrando toda la Calculadora de un día para el otro. Este
            # chequeo cubre exactamente ese caso: si el scrape+matching de
            # hoy no encontró NINGÚN curso, se trata igual que un fallo y
            # se conservan los precios ya publicados en vez de vaciarlos.
            print(
                "  aviso: el scraping no tiró ningún error pero no matcheó NINGÚN curso con precio "
                "público hoy; se conservan los precios ya publicados en vez de vaciar la Calculadora",
                file=sys.stderr,
            )
            try:
                _precios_diagnosticar_catalogo_vacio()
            except Exception as e:
                # El diagnóstico es solo para dejar pistas en el log; si él
                # mismo falla, no debe impedir que la corrida conserve los
                # precios publicados y siga su curso normal.
                print(f"  aviso: el diagnóstico de catálogo vacío también falló ({e})", file=sys.stderr)
            publicados = leer_precios_publicados()
            precios_data = sorted(publicados.values(), key=lambda c: c["titulo"]) if publicados else []
        else:
            # Mergea país por país con lo que ya está publicado: evita que un
            # hueco puntual del scrape de hoy (una sola página de un solo país
            # que falló) borre un precio ya conocido para ese país en vez de
            # mostrarlo (ver fusionar_con_precios_publicados).
            precios_data = fusionar_con_precios_publicados(precios_data)
        print(f"  {len(precios_data)} cursos con precio público matcheado", file=sys.stderr)
    except Exception as e:
        # La calculadora de precios es una funcionalidad adicional: si el
        # scraping de coderhouse.com falla por completo (sitio caído,
        # cambio de HTML, etc.) no debe tirar abajo la actualización de
        # comisiones. Antes esto dejaba precios_data en una lista vacía,
        # lo que BORRABA TODA la Calculadora en el index.html resultante
        # (no solo un país de un curso, sino los precios de los ~59 cursos)
        # apenas se publicara esta corrida. Ahora, en su lugar, se conserva
        # lo que ya estaba publicado: una corrida con el scraping caído no
        # debe dejar la Calculadora peor que como estaba.
        publicados = leer_precios_publicados()
        precios_data = sorted(publicados.values(), key=lambda c: c["titulo"]) if publicados else []
        print(
            f"  aviso: no se pudieron traer precios ({e}); se conservan los {len(precios_data)} "
            "precios ya publicados en vez de vaciar la Calculadora esta corrida",
            file=sys.stderr,
        )

    html = render_html(rows, precios_data)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        f.write(html)

    print(f"Listo: {OUTPUT_PATH} ({len(rows)} comisiones, {len(precios_data)} precios)", file=sys.stderr)


if __name__ == "__main__":
    main()
