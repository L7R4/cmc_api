from app.db.base import Base, AuditMixin

from app.db.models.legacy import (
    Avisos, Clinicas, CodigoDescripcion, CodigoNomenclador,
    Codigoprestacionswiss, Consulta, EspeCod, EspeCodSwiss,
    GuardarIoscor, GuardarRefacturacion, MedicoObraSocial,
    Nomenclador, NomencladorIoscor, Paciente,
    UnidadNomenclador, UnidadNomenclador10, UnidadNomenclador7,
    UnidadNomencladorInf, UsuarioColegio, ValidarUsuario,
    ValorFijo, ValorNomencladoFijo, ValorNomencladoSwiss,
    ValorNomencladorNacional, ValorPrestacion10,
    ValorPrestacion7, ValorPrestacionInf,
)

from app.db.models.medico import ListadoMedico, Documento
from app.db.models.liquidacion import (
    GuardarAtencion, Pago, Liquidacion,
    DetalleLiquidacion, PagoMedico, Recibo,
)
from app.db.models.financiero import (
    LoteAjuste, Ajuste, Conceptos, SocioDescuento,
    Deduccion, DeduccionAplicacion,
    LiquidacionAdelanto, LiquidacionAdelantoItem, Compensacion,
    RetencionGananciasEscala, RetencionGananciasTramo, RetencionGanancias,
)
from app.db.models.catalogs import (
    Especialidad, ObrasSociales, Periodos, ValorPrestacion,
    PeriodosDoctor, ValoresBoletin, ValoresBoletinHistorial, ValoresObrasocial,
    BoletinObservacion, BoletinObservacionPlantilla,
    ObraSocialDocumento, ObraSocialPago,
    ValoresEticos,
)
from app.db.models.rbac import Role, Permission, UserRole, RolePermission, UserPermission
from app.db.models.sesiones import RefreshToken
from app.db.models.auditoria import AuditLog, AuditLogFacturacion
from app.db.models.contenido import Noticia, DocumentoNoticias, NoticiaObraSocial, PublicidadMedico
from app.db.models.solicitud import SolicitudRegistro
from app.db.models.solicitud_cambio import SolicitudCambioMedico
from app.db.models.beneficios import Beneficio
# AvisoPush (tabla avisos_push) — NO confundir con el `Avisos` legacy de arriba.
from app.db.models.avisos_push import AvisoPush
from app.db.models.dispositivos_push import DispositivoPush
# Padrón de OSPM: es `clientes_ospm`, la tabla del legacy (padrón único).
from app.db.models.padron_ospm import ClientesOspm
from app.db.models.cmc_facturacion import (
    DetalleFacturacionCMC, DetalleDocumento, FacturacionCMC, Afiliado, PeriodoMedicoActual, ExportPreset,
    FacturacionArchivo, FacturacionArchivoItem,
)
from app.db.models.nomenclador_cmc import (
    NomencladorCMC, MedicoCodigoHabilitado,
    Homologador, Galeno, GalenoPlantilla, Valor, ValorComponente,
    HistorialPrecioCodigo, ValorDocumento,
    NomencladorNacional, ValorEspecialidad, NomencladorDescripcionLegacy,
    NomencladorPlantillaEspecialidad, CodigoObraSocial, DocumentacionCodigoMedico,
    NomencladorNivelado, NomencladorNiveladoCodigo, NomencladorNivel,
)
# Datos del propio Colegio (CUIT, CBU, teléfonos, casillas de correo).
from app.db.models.institucion import Institucion, InstitucionTelefono, InstitucionEmail
# Calendarios del Colegio: feriados, cumpleaños y tareas del mes.
from app.db.models.agenda import AgendaEvento
from app.db.models.agenda_avisos import AgendaAviso
# Cuaderno de tareas personal del Inicio del panel.
from app.db.models.tareas_dia import TareaDia

__all__ = [
    "Base", "AuditMixin",
    # legacy
    "Avisos", "Clinicas", "CodigoDescripcion", "CodigoNomenclador",
    "Codigoprestacionswiss", "Consulta", "EspeCod", "EspeCodSwiss",
    "GuardarIoscor", "GuardarRefacturacion", "MedicoObraSocial",
    "Nomenclador", "NomencladorIoscor", "Paciente",
    "UnidadNomenclador", "UnidadNomenclador10", "UnidadNomenclador7",
    "UnidadNomencladorInf", "UsuarioColegio", "ValidarUsuario",
    "ValorFijo", "ValorNomencladoFijo", "ValorNomencladoSwiss",
    "ValorNomencladorNacional", "ValorPrestacion10",
    "ValorPrestacion7", "ValorPrestacionInf",
    # medico
    "ListadoMedico", "Documento",
    # liquidacion
    "GuardarAtencion", "Pago", "Liquidacion",
    "DetalleLiquidacion", "PagoMedico", "Recibo",
    # financiero
    "LoteAjuste", "Ajuste", "Conceptos", "SocioDescuento",
    "LiquidacionAdelanto", "LiquidacionAdelantoItem", "Compensacion",
    "RetencionGananciasEscala", "RetencionGananciasTramo", "RetencionGanancias",
    "Deduccion", "DeduccionAplicacion",
    # catalogs
    "Especialidad", "ObrasSociales", "Periodos", "PeriodosDoctor",
    "ValoresBoletin", "ValoresBoletinHistorial", "ValoresObrasocial", "ValorPrestacion",
    "BoletinObservacion", "BoletinObservacionPlantilla",
    "ObraSocialDocumento", "ObraSocialPago",
    "ValoresEticos",
    # rbac
    "Role", "Permission", "UserRole", "RolePermission", "UserPermission",
    # sesiones (refresh tokens revocables)
    "RefreshToken",
    # auditoria
    "AuditLog",
    # contenido
    "Noticia", "DocumentoNoticias", "NoticiaObraSocial", "PublicidadMedico",
    # solicitud
    "SolicitudRegistro",
    # solicitudes de cambio de datos (app móvil)
    "SolicitudCambioMedico",
    # beneficios / convenios para socios
    "Beneficio",
    # avisos push para la app móvil (tabla avisos_push, distinta del legacy Avisos)
    "AvisoPush",
    # tokens de dispositivo del app móvil (destinatarios del push)
    "DispositivoPush",
    "ClientesOspm",
    # cmc_facturacion (detalle/facturacion CMC + padrón afiliado + período médico)
    "DetalleFacturacionCMC", "DetalleDocumento", "FacturacionCMC", "Afiliado", "PeriodoMedicoActual", "ExportPreset",
    "FacturacionArchivo", "FacturacionArchivoItem",
    # nomenclador / valores (sistema nuevo)
    "NomencladorCMC", "MedicoCodigoHabilitado",
    "Homologador", "Galeno", "GalenoPlantilla", "Valor", "ValorComponente",
    "HistorialPrecioCodigo", "ValorDocumento",
    "NomencladorNacional", "ValorEspecialidad", "NomencladorDescripcionLegacy",
    "NomencladorPlantillaEspecialidad", "CodigoObraSocial", "DocumentacionCodigoMedico",
    "NomencladorNivelado", "NomencladorNiveladoCodigo", "NomencladorNivel",
    # datos institucionales del Colegio
    "Institucion", "InstitucionTelefono", "InstitucionEmail",
    # calendarios (feriados, cumpleaños, tareas del mes)
    "AgendaEvento",
    "AgendaAviso",
    # cuaderno de tareas personal del Inicio
    "TareaDia",
    # validaciones con obras sociales (tablas propias, no legacy)
]
