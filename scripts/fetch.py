"""Descarga datos crudos de todas las fuentes y los guarda en data/raw/<fecha>.json.

Cada fuente se guarda con su estado; si una falla, el resto sigue.
"""
import datetime as dt
import json
import pathlib
import sys

import requests
import urllib3

urllib3.disable_warnings()
UA = {"User-Agent": "Mozilla/5.0 (monitor-inversiones; github.com/erazzetti)", "Accept": "application/json"}
AD = "https://api.argentinadatos.com/v1"
BCRA = "https://api.bcra.gob.ar/estadisticas/v4.0/monetarias"
BYMA = "https://open.bymadata.com.ar/vanoms-be-core/rest/api/bymadata/free/"

# Variables BCRA (id -> nombre)
BCRA_VARS = {
    1: "reservas", 4: "tc_minorista", 5: "a3500", 7: "badlar", 12: "pf30_promedio",
    27: "ipc_mensual", 28: "ipc_interanual", 29: "rem_12m", 30: "cer", 31: "uva",
    44: "tamar", 150: "pase_1d_terceros",
}


def get(url, **kw):
    r = requests.get(url, headers=UA, timeout=40, **kw)
    r.raise_for_status()
    return r.json()


def safe(fn, *a, **kw):
    try:
        return {"ok": True, "data": fn(*a, **kw)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": repr(e)[:300]}


def bcra_series(hoy):
    out = {}
    desde = (hoy - dt.timedelta(days=75)).isoformat()
    for vid, name in BCRA_VARS.items():
        out[name] = safe(lambda v=vid: requests.get(
            f"{BCRA}/{v}", params={"desde": desde, "hasta": hoy.isoformat(), "limit": 500},
            headers=UA, timeout=40, verify=False).json())
    return out


def byma_cauciones():
    body = {"excludeZeroPxAndQty": True, "T2": True, "T1": False, "T0": False}
    r = requests.post(BYMA + "cauciones", json=body, headers=UA, timeout=30, verify=False)
    r.raise_for_status()
    return r.json()


def futuros_dlr(hoy):
    """Precios de ajuste de futuros de dólar (DLR) de A3 Mercados (ex Matba Rofex), últimos 7 días.

    Endpoint público de precios de cierre; si cambia el formato, calc.py guarda una muestra cruda
    en el snapshot para poder ajustar el parser.
    """
    desde = (hoy - dt.timedelta(days=7)).isoformat()
    base = "https://apicem.matbarofex.com.ar/api/v2/closing-prices"
    intentos = [
        {"product": "DLR", "segment": "Monedas", "type": "FUT", "excludeEmptyVol": "false",
         "from": desde, "to": hoy.isoformat()},
        {"product": "DLR", "from": desde, "to": hoy.isoformat()},
    ]
    res = None
    for p in intentos:
        res = safe(get, base, params=p)
        if res["ok"] and res["data"]:
            return res | {"params": p}
    return res


def main():
    hoy = dt.datetime.now(dt.timezone(dt.timedelta(hours=-3))).date()
    raw = {"fecha": hoy.isoformat(), "hora_utc": dt.datetime.utcnow().isoformat(timespec="seconds")}
    raw["dolarapi"] = safe(get, "https://dolarapi.com/v1/dolares")
    raw["iol_worker"] = safe(get, "https://iol-proxy.erazzetti.workers.dev")
    raw["d912_bonds"] = safe(get, "https://data912.com/live/arg_bonds")
    raw["d912_notes"] = safe(get, "https://data912.com/live/arg_notes")
    raw["d912_mep"] = safe(get, "https://data912.com/live/mep")
    raw["byma_cauciones"] = safe(byma_cauciones)
    for cand in ["finanzas/tasas/cauciones", "finanzas/cauciones", "finanzas/tasas/caucion"]:
        res = safe(get, f"{AD}/{cand}")
        if res["ok"]:
            raw["ad_cauciones"] = res | {"endpoint": cand}
            break
    else:
        raw["ad_cauciones"] = res
    raw["ad_plazofijo"] = safe(get, f"{AD}/finanzas/tasas/plazoFijo")
    raw["ad_cuentas_remuneradas"] = safe(get, f"{AD}/finanzas/fci/otros/ultimo")
    raw["ad_riesgo"] = safe(get, f"{AD}/finanzas/indices/riesgo-pais/ultimo")
    raw["ad_inflacion"] = safe(get, f"{AD}/finanzas/indices/inflacion")
    raw["ad_feriados"] = safe(get, f"{AD}/feriados/{hoy.year}")
    for tipo in ["mercadoDinero", "rentaFija"]:
        raw[f"fci_{tipo}_hoy"] = safe(get, f"{AD}/finanzas/fci/{tipo}/ultimo")
        raw[f"fci_{tipo}_prev"] = safe(get, f"{AD}/finanzas/fci/{tipo}/penultimo")
    # Cuotapartes de hace ~7 y ~30 días (para rendimientos 7d/30d sin esperar a juntar historial propio).
    # Se prueba la fecha objetivo y hasta 4 días antes (fines de semana/feriados).
    for tipo in ["mercadoDinero", "rentaFija"]:
        for n in (7, 30):
            # el endpoint por fecha trae solo los fondos que publicaron ese día: se juntan 7 días hacia atrás
            # y se queda el valor más reciente de cada fondo
            mejor, err = {}, None
            for k in range(7):
                f = hoy - dt.timedelta(days=n + k)
                res = safe(get, f"{AD}/finanzas/fci/{tipo}/{f:%Y/%m/%d}")
                if not res["ok"]:
                    err = res
                    continue
                for x in res["data"] or []:
                    if isinstance(x, dict) and x.get("vcp") and x.get("fondo"):
                        x.setdefault("fecha", f.isoformat())
                        if x["fondo"] not in mejor or x["fecha"] > mejor[x["fondo"]]["fecha"]:
                            mejor[x["fondo"]] = x
            raw[f"fci_{tipo}_d{n}"] = ({"ok": True, "data": list(mejor.values()),
                                        "fecha_pedida": (hoy - dt.timedelta(days=n)).isoformat()}
                                       if mejor else (err or {"ok": False, "error": "sin datos"}))
    raw["futuros_dlr"] = futuros_dlr(hoy)
    raw["bcra"] = bcra_series(hoy)

    out = pathlib.Path("data/raw"); out.mkdir(parents=True, exist_ok=True)
    (out / f"{hoy}.json").write_text(json.dumps(raw, ensure_ascii=False))
    estado = {k: (v.get("ok") if isinstance(v, dict) and "ok" in v else "-") for k, v in raw.items() if k != "bcra"}
    estado["bcra"] = {k: v["ok"] for k, v in raw["bcra"].items()}
    print(json.dumps(estado, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
