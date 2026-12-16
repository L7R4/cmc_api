from fastapi import APIRouter

from app.modules.nomenclador.routes_nomenclador import router as nomenclador_router
from app.modules.nomenclador.routes_nomenclador_nacional import (
    router as nomenclador_nacional_router,
)
from app.modules.nomenclador.routes_homologador import router as homologador_router
from app.modules.nomenclador.routes_galenos import router as galenos_router
from app.modules.nomenclador.routes_codigos_os import router as codigos_os_router
from app.modules.nomenclador.routes_nivelados import router as nivelados_router
from app.modules.nomenclador.routes_valores import router as valores_nm_router
from app.modules.nomenclador.routes_importar_fijos import router as importar_fijos_router
from app.modules.nomenclador.routes_copiar_os import router as copiar_os_router
from app.modules.nomenclador.routes_valores_documentos import (
    router as valores_nm_documentos_router,
)
from app.modules.importaciones.routes import router as importaciones_router
from app.modules.nomenclador.routes_reportes import router as reportes_nm_router

from app.modules.archivos.routes import router as archivos_router
from app.modules.avisos.routes import router as avisos_router
from app.modules.tareas.routes import router as tareas_router
from app.modules.beneficios.routes import router as beneficios_router
from app.modules.beneficios.routes import router_socio as beneficios_socio_router
from app.modules.auditoria.routes import router as auditoria_router
from app.modules.catalogs.routes_especialidades import router as especialidades_router
from app.modules.catalogs.routes_obras_sociales import router as obras_social_router
# «Pagos» de obra social deshabilitado a pedido del Colegio — ver el docstring
# de ObraSocialPago en app/db/models/catalogs.py para reactivarlo.
# from app.modules.catalogs.routes_os_pagos import router as os_pagos_router
from app.modules.catalogs.routes_periodos import router as periodos_router
from app.modules.catalogs.routes_normas import router as normas_boletin_router
from app.modules.catalogs.routes_observaciones import router as observaciones_boletin_router
from app.modules.catalogs.routes_valores import router as valores_boletin_router
from app.modules.catalogs.routes_valores_eticos import router as valores_eticos_router
from app.modules.contenido.routes_noticias import router as noticias_router
from app.modules.contenido.routes_publicidad import router as publicidades_medico_router
from app.modules.deducciones.routes import router as deducciones_router
from app.modules.deducciones.routes_conceptos import router as conceptos_router
from app.modules.deducciones.routes_cobranzas import router as cobranzas_router
from app.modules.exports.routes import router as exports_router
from app.modules.reportes.routes import router as reportes_router
from app.modules.facturacion.routes import router as facturacion_router
from app.modules.facturacion.export.routes import router as facturacion_export_router
from app.modules.liquidacion.routes import router as liquidacion_router
from app.modules.lotes.routes import router as lotes_router
from app.modules.lotes.factura_refact import router as lotes_factura_refact_router
from app.modules.adelantos.routes import router as adelantos_router
from app.modules.compensaciones.routes import router as compensaciones_router
from app.modules.retenciones.routes import router as retenciones_router
from app.modules.medicos.routes import router as medicos_router
from app.modules.padrones.routes import router as padrones_router
from app.modules.pagos.routes import router as pagos_router
from app.modules.planillas.routes import router as planillas_router
from app.modules.institucion.routes import router as institucion_router
from app.modules.agenda.routes import router as agenda_router
from app.modules.rbac.routes import router as rbac_router
from app.modules.solicitudes.routes import router as solicitudes_router
from app.modules.solicitudes_cambio.routes import router as solicitudes_cambio_router
from app.modules.solicitudes_cambio.routes import (
    router_socio as solicitudes_cambio_socio_router,
)
from app.modules.validaciones.routes import router as validaciones_router
from app.modules.validaciones.routes_portales import router as validaciones_portales_router

# Mobile app (cmc-app) BFF — read-only, additive; see app/modules/mobile/routes.py
from app.modules.mobile.routes import router as mobile_router

api_router = APIRouter()

api_router.include_router(medicos_router, prefix="/medicos", tags=["Medicos"])
api_router.include_router(padrones_router, prefix="/padrones", tags=["Padrones Médico"])
# «Pagos» de obra social deshabilitado (ver el import comentado arriba).
# api_router.include_router(os_pagos_router, prefix="/obras_social", tags=["Obras Sociales"])
api_router.include_router(obras_social_router, prefix="/obras_social", tags=["Obras Sociales"])
api_router.include_router(especialidades_router, prefix="/especialidades", tags=["Especialidades"])
api_router.include_router(periodos_router, prefix="/periodos", tags=["Periodos"])
api_router.include_router(valores_boletin_router, prefix="/valores", tags=["ValoresBoletin"])
api_router.include_router(observaciones_boletin_router, prefix="/boletin", tags=["BoletinObservaciones"])
api_router.include_router(normas_boletin_router, prefix="/boletin", tags=["BoletinNormas"])
api_router.include_router(valores_eticos_router, prefix="/valores-eticos", tags=["ValoresEticos"])

api_router.include_router(pagos_router, prefix="/pagos", tags=["Pagos"])
api_router.include_router(lotes_router, prefix="/lotes", tags=["Lotes de Ajuste"])
api_router.include_router(lotes_factura_refact_router, prefix="/lotes", tags=["Lotes de Ajuste"])
api_router.include_router(adelantos_router, prefix="/adelantos", tags=["Adelantos"])
api_router.include_router(compensaciones_router, prefix="/compensaciones", tags=["Compensaciones"])
api_router.include_router(retenciones_router, prefix="/retenciones", tags=["Retenciones"])
api_router.include_router(liquidacion_router, prefix="/liquidacion", tags=["Liquidacion"])
api_router.include_router(facturacion_router, prefix="/facturacion", tags=["Facturación"])
api_router.include_router(facturacion_export_router, prefix="/facturacion", tags=["Facturación"])
api_router.include_router(validaciones_router, prefix="/validaciones", tags=["Validaciones O.S."])
api_router.include_router(validaciones_portales_router, prefix="/validaciones", tags=["Validaciones O.S."])
api_router.include_router(deducciones_router, prefix="/deducciones", tags=["Deducciones - Generar"])
api_router.include_router(conceptos_router, prefix="/conceptos", tags=["Conceptos"])
api_router.include_router(cobranzas_router, prefix="/cobranzas", tags=["Cobranzas"])

api_router.include_router(solicitudes_router, prefix="/solicitudes", tags=["Solicitudes"])
# Los routers "socio" van ANTES que el ABM correspondiente: comparten prefijo y
# el ABM tiene rutas con parámetro (/{id}) que si no podrían ganarle el match.
api_router.include_router(
    solicitudes_cambio_socio_router,
    prefix="/solicitudes-cambio",
    tags=["Solicitudes de Cambio"],
)
api_router.include_router(
    solicitudes_cambio_router, prefix="/solicitudes-cambio", tags=["Solicitudes de Cambio"]
)
api_router.include_router(
    beneficios_socio_router, prefix="/beneficios", tags=["Beneficios"]
)
api_router.include_router(beneficios_router, prefix="/beneficios", tags=["Beneficios"])
api_router.include_router(avisos_router, prefix="/avisos", tags=["Avisos"])
api_router.include_router(tareas_router, prefix="/tareas", tags=["Tareas del Inicio"])
api_router.include_router(noticias_router, prefix="/noticias", tags=["Noticias"])
api_router.include_router(planillas_router, prefix="/planillas", tags=["Planillas de Consulta"])
api_router.include_router(publicidades_medico_router, prefix="/publicidad-medicos", tags=["publicidad-medicos"])
api_router.include_router(exports_router, prefix="/exports", tags=["exports"])
api_router.include_router(
    reportes_router, prefix="/reportes", tags=["Reportes y Estadísticas"]
)

# Datos del propio Colegio (CUIT, CBU, contactos) y los tres calendarios.
api_router.include_router(institucion_router, prefix="/institucion", tags=["Institución"])
# `/mes` es una ruta estática y el router no tiene ningún `/{algo}` a ese nivel
# que pueda taparla, así que el orden interno del módulo alcanza.
api_router.include_router(agenda_router, prefix="/agenda", tags=["Agenda"])

api_router.include_router(rbac_router, prefix="/admin/rbac", tags=["Rbac"])
api_router.include_router(auditoria_router, prefix="/auditoria", tags=["Auditoría"])
# Entrega autorizada de adjuntos. Reemplaza el servido público de /uploads/*;
# ver app/modules/archivos/routes.py y S6 en docs/api/AUDITORIA_SEGURIDAD.md.
api_router.include_router(archivos_router, prefix="/archivos", tags=["Archivos"])

# ── Nomenclador y Valores ─────────────────────────────────────────────────────
api_router.include_router(nomenclador_router,  prefix="/nomenclador",     tags=["Nomenclador"])
api_router.include_router(
    nomenclador_nacional_router, prefix="/nomenclador_nacional", tags=["Nomenclador Nacional"],
)
api_router.include_router(homologador_router,  prefix="/homologador",     tags=["Homologador"])
api_router.include_router(galenos_router,      prefix="/galenos",         tags=["Galenos"])
api_router.include_router(codigos_os_router,   prefix="/codigos_os",      tags=["Códigos por obra social"])
api_router.include_router(nivelados_router,    prefix="/nomencladores_nivelados", tags=["Nomencladores nivelados"])
# Antes que `valores_nm_router`: comparten prefijo y ese router tiene `/{id}`,
# que le ganaría el match a `/documentos` (y respondería 422, no 404).
api_router.include_router(valores_nm_documentos_router, prefix="/valores_nm", tags=["Valores"])
api_router.include_router(importar_fijos_router, prefix="/valores_nm", tags=["Valores"])
api_router.include_router(copiar_os_router, prefix="/valores_nm", tags=["Valores"])
api_router.include_router(valores_nm_router,   prefix="/valores_nm",      tags=["Valores"])
api_router.include_router(reportes_nm_router,  prefix="/reportes_nm",     tags=["Reportes Valores"])

# ── Importaciones masivas (reportes de obras sociales) ────────────────────────
api_router.include_router(importaciones_router, prefix="/importaciones", tags=["Importaciones"])

# ── Mobile app BFF (cmc-app) ──────────────────────────────────────────────────
api_router.include_router(mobile_router, prefix="/mobile", tags=["Mobile"])
