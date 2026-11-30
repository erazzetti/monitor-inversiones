"""Probe de fuentes: guarda una muestra de cada respuesta en probe/ para inspección."""
import json, os, pathlib, requests, urllib3

urllib3.disable_warnings()
OUT = pathlib.Path("probe"); OUT.mkdir(exist_ok=True)
UA = {"User-Agent": "Mozilla/5.0 monitor-inversiones", "Accept": "application/json"}

GET = {
    "iol_worker": "https://iol-proxy.erazzetti.workers.dev",
    "dolarapi": "https://dolarapi.com/v1/dolares",
    "ad_plazofijo": "https://api.argentinadatos.com/v1/finanzas/tasas/plazoFijo",
    "ad_fci_mm": "https://api.argentinadatos.com/v1/finanzas/fci/mercadoDinero/ultimo",
    "ad_fci_rf": "https://api.argentinadatos.com/v1/finanzas/fci/rentaFija/ultimo",
    "ad_fci_otros": "https://api.argentinadatos.com/v1/finanzas/fci/otros/ultimo",
    "ad_rendimientos": "https://api.argentinadatos.com/v1/finanzas/rendimientos",
    "ad_inflacion": "https://api.argentinadatos.com/v1/finanzas/indices/inflacion",
    "ad_riesgo": "https://api.argentinadatos.com/v1/finanzas/indices/riesgo-pais/ultimo",
    "ad_dolares": "https://api.argentinadatos.com/v1/cotizaciones/dolares",
    "ad_feriados": "https://api.argentinadatos.com/v1/feriados/2026",
    "bcra_v4_list": "https://api.bcra.gob.ar/estadisticas/v4.0/monetarias",
    "bcra_v3_list": "https://api.bcra.gob.ar/estadisticas/v3.0/monetarias",
    "data912_bonds": "https://data912.com/live/arg_bonds",
    "data912_notes": "https://data912.com/live/arg_notes",
    "data912_mep": "https://data912.com/live/mep",
    "data912_ccl": "https://data912.com/live/ccl",
    "data912_corp": "https://data912.com/live/arg_corp",
    "data912_caucion": "https://data912.com/live/arg_cauciones",
    "data912_caucion2": "https://data912.com/live/cauciones",
    "data912_root": "https://data912.com/",
    "data912_docs": "https://data912.com/openapi.json",
}
BYMA = "https://open.bymadata.com.ar/vanoms-be-core/rest/api/bymadata/free/"
POST = {f"byma_{k}": BYMA + k for k in [
    "cauciones", "cauciones-seriales", "short-term-government-bonds", "government-bonds", "lebacs",
    "index-price", "public-bonds"]}
BODY = {"excludeZeroPxAndQty": True, "T2": True, "T1": False, "T0": False,
        "Content-Type": "application/json"}

summary = {}
def save(name, r):
    txt = r.text
    summary[name] = {"status": r.status_code, "len": len(txt)}
    (OUT / f"{name}.txt").write_text(txt if name.startswith("bcra") else txt[:60000])

for n, u in GET.items():
    try:
        save(n, requests.get(u, headers=UA, timeout=30, verify=not n.startswith("bcra")))
    except Exception as e:
        summary[n] = {"error": repr(e)[:300]}
for n, u in POST.items():
    try:
        save(n, requests.post(u, json=BODY, headers=UA, timeout=30, verify=False))
    except Exception as e:
        summary[n] = {"error": repr(e)[:300]}
(OUT / "_summary.json").write_text(json.dumps(summary, indent=1))
print(json.dumps(summary, indent=1))
