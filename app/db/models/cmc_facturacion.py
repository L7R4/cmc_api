import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import DECIMAL, JSON, BigInteger, Boolean, Date, DateTime, Enum, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class DetalleFacturacionCMC(Base):
    """Tabla detalle_facturacion (co-propiedad con CMC).

    Lectura para las filas importadas de CMC; lectura **y escritura** para las
    prestaciones que carga el Colegio desde el módulo `facturacion`.
    """
    __tablename__ = "detalle_facturacion"

    id_detalle_prestaciones: Mapped[int] = mapped_column(Integer, primary_key=True)
    periodo: Mapped[str] = mapped_column(String(6), nullable=False)
    # NRO_SOCIO del MÉDICO que cobra. Siempre un médico real (`es_organizacion=0`): el
    # médico es siempre quien recibe la plata, aun cuando la prestación se haya hecho
    # bajo una clínica (en ese caso la clínica va en `cod_clinica`). Sin FK real.
    cod_med: Mapped[str] = mapped_column(String(20), nullable=False)
    categoria: Mapped[Optional[str]] = mapped_column(String(1))
    nro_orden: Mapped[Optional[str]] = mapped_column(String(30))
    cod_obr: Mapped[Optional[str]] = mapped_column(String(10))
    cod_nom: Mapped[Optional[str]] = mapped_column(String(20))
    # Fila de nm_nomenclador con la que se cotizó la prestación. `cod_nom` (el string
    # de código) es identidad suficiente desde la fase 3 de la reestructura del
    # nomenclador (codigo es único), pero se guarda igual el id resuelto para no tener
    # que buscarlo de nuevo en cada lectura. Sin FK real — la tabla es co-propiedad de
    # CMC. NULL en las filas importadas cuyo código ya no existe en el catálogo.
    nomenclador_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    # Vía quirúrgica de la prestación: 'T' tradicional, 'L' laparoscópica, NULL = no
    # aplica. Reemplaza el diseño anterior de "un código por técnica" (ver
    # app/modules/nomenclador/service_vias.py). No confundir con las columnas legacy
    # CMC `urgencia`/`nro_vias` (sin uso en este módulo).
    via: Mapped[Optional[str]] = mapped_column(String(1))
    tpo_funcion: Mapped[Optional[str]] = mapped_column(String(5))
    sesion: Mapped[Optional[int]] = mapped_column(Integer)
    cantidad: Mapped[Optional[int]] = mapped_column(Integer)
    honorarios: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(14, 2))
    gastos: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(14, 2))
    ayudante: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(14, 2))
    importe_total: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(14, 2))
    manual: Mapped[Optional[str]] = mapped_column(String(1))
    # DEPRECADA (2026-07-31) — la API ya NO la escribe: siempre queda NULL. El front sigue
    # ENVIANDO `cod_med_ejecutor` en el request, pero es solo la señal que le dice al
    # backend cómo repartir los códigos: si el `cod_med` seleccionado es una clínica, el
    # ejecutor pasa a `cod_med` y la clínica a `cod_clinica`. Conserva los valores del
    # período en que sí se persistía. Ver `service.resolver_prestador`.
    cod_med_ejecutor: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # Identificador del paciente: DNI **o** nro de afiliado de la obra social (que es
    # alfanumérico y puede llevar separadores, ej. "1231233/00"). La columna es
    # varchar(20) en la DB legacy — el modelo la declaraba 15 por error.
    dni_p: Mapped[Optional[str]] = mapped_column(String(20))
    nom_ape_p: Mapped[Optional[str]] = mapped_column(String(100))
    # Legacy CMC, sin uso: la API del Colegio nunca la escribió ni la lee (reemplazada
    # por `tipo`). Queda NULL en toda fila cargada por este módulo.
    tpo_serv: Mapped[Optional[str]] = mapped_column(String(1))
    # NRO_SOCIO de la CLÍNICA (listado_medico con `es_organizacion=1`) bajo la que se
    # ejecutó la prestación. NULL = el médico factura por sí mismo. Derivada por el
    # backend del `cod_med` que selecciona el front, nunca se envía sueltA.
    # `bigint` desde la migración e9f0a1b2c3d4 (los NRO_SOCIO llegan a 76910; antes era
    # smallint y desbordaba). 0 = sentinel legacy "sin clínica" en las filas de CMC.
    cod_clinica: Mapped[Optional[int]] = mapped_column(BigInteger)
    fecha_practica: Mapped[Optional[datetime.date]] = mapped_column(Date)
    # Fecha en que se prescribió la práctica. Sólo la piden las O.S. de
    # `service.OBRAS_CON_FECHA_PRESCRIPCION` (426 y 271), donde es obligatoria; NULL en el
    # resto y en las filas cargadas antes de que existiera el campo.
    fecha_prescripcion: Mapped[Optional[datetime.date]] = mapped_column(Date)
    # 'S' cuando la prestación se hizo en una clínica (`cod_clinica` presente), sea la
    # clínica el prestador o sólo el ámbito. NULL si el médico factura solo. Reactivada
    # el 2026-07-31; los valores del histórico CMC ('C'/'P'/'L'…) son de otra semántica.
    # ⚠ Es una MARCA para quien mire la tabla, NO el discriminador — 'Sanatorio' vs
    # 'Honorarios individuales' se decide por `tipo`. Nada del código depende de ella.
    tipo_orden: Mapped[Optional[str]] = mapped_column(String(1))
    porc: Mapped[Optional[int]] = mapped_column(Integer)
    cod_med_indica: Mapped[Optional[str]] = mapped_column(String(20))
    codigo_oms: Mapped[Optional[str]] = mapped_column(String(20))
    diag: Mapped[Optional[str]] = mapped_column(Text)
    nro_vias: Mapped[Optional[int]] = mapped_column(Integer)
    fin_semana: Mapped[Optional[str]] = mapped_column(String(1))
    nocturno: Mapped[Optional[str]] = mapped_column(String(1))
    feriado: Mapped[Optional[str]] = mapped_column(String(2))
    urgencia: Mapped[Optional[str]] = mapped_column(String(1))
    estado: Mapped[Optional[str]] = mapped_column(String(2))
    usuario: Mapped[Optional[str]] = mapped_column(String(30))
    # Fecha/hora de CARGA de la prestación (no de práctica: para eso está
    # `fecha_practica`). Columna física preexistente de CMC —
    # `timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP`, sin ON UPDATE— que el ORM
    # venía ignorando: MySQL la llenaba sola en cada INSERT. Se mapea sólo para
    # leerla y ordenar por ella; la API nunca la escribe.
    #
    # `server_default` y NADA de default en Python a propósito: SQLAlchemy omite la
    # columna del INSERT y el valor lo fija el servidor (mismo reloj para todas las
    # filas), igual que `FacturacionCMC.created`. Y NADA de `onupdate`: un PATCH no
    # tiene que reflotar la prestación a la cabeza del listado.
    created: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    id_especialidad: Mapped[Optional[int]] = mapped_column(Integer)
    # Desglose del cálculo del lookup (modo automático). NULL en CMC y modo manual.
    calculo_snapshot: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    # Categorización única (reemplaza el uso de tpo_serv/tipo_orden en la API):
    # Consulta | Practica | Honorarios individuales | Sanatorio. Derivada: Sanatorio si
    # hay clínica, si no la categoria del nomenclador. Las columnas viejas coexisten.
    tipo: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    # Vínculo ayudante/gastos → fila del médico (cabeza del equipo). NULL si factura solo.
    grupo_equipo_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # `guardar_atencion.ID` de origen — columna física legacy, la puebla el importador
    # CMC (`scripts/import_facturacion_cmc.py` la conoce, pero nunca estuvo declarada en
    # este modelo). NULL en toda fila cargada por la API. Clave de idempotencia de
    # `scripts/migrar_guardar_atencion.py`.
    ga_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    # Quién cargó la prestación: 'medico' (portal del médico) o 'colegio'. Gatea qué
    # fase de la cabecera controla su edición. Histórico → 'colegio'.
    origen_carga: Mapped[str] = mapped_column(
        String(10), nullable=False, server_default="colegio"
    )
    # Checkbox de auditoría del colegio sobre la prestación cargada. No participa
    # del cálculo ni de los gates de edición/cierre — es solo un marcador manual.
    revisado: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # Visibilidad para el médico ("recepción"): true = el período (cod_obr+periodo,
    # sin distinguir versión) tiene al menos una fila publicada. Se escribe SOLO
    # desde `service.publicar_periodo()` (botón "Publicado/No publicado" en "Ver
    # períodos") — no forma parte de ningún form de edición de prestación.
    publicado: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # Número de autorización de la obra social para la prestación. Nullable — no todas
    # las OS/prestaciones lo requieren; se carga/edita como cualquier otro campo simple.
    autorizacion: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    # Versión de la factura a la que pertenece la prestación dentro del par (cod_obr,
    # periodo). 1 = factura original; 2+ = facturas complementarias (prestaciones que
    # llegaron por excepción luego de cerrar/enviar el período — se reenvían aparte a la
    # OS con nota de crédito externa). Histórico → 1.
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    # Prestación cargada en $0 porque el código estaba dado de alta en la O.S. pero
    # todavía sin precio (`CARGA_SIN_PRECIO`). Guarda QUÉ conceptos hay que cotizar al
    # revalorizar ("H", "G", "A" combinados, ej. "HG"), porque con todo en $0 ya no
    # se puede deducir de los montos. NULL = valorizada. Ver `revalorizar.py`.
    sin_valorizar: Mapped[Optional[str]] = mapped_column(String(3), nullable=True)

    # ── Validación contra la obra social (módulo `validaciones`) ──────────────
    # Las prestaciones que el médico valida contra el portal/servicio de la O.S.
    # se guardan en esta misma tabla (origen_carga='medico'). Estas columnas son
    # lo que el circuito de facturación no tenía dónde guardar. NULL/0 en toda
    # fila que no venga de una validación (carga del Colegio, importación CMC).
    #
    # Estado que devolvió la O.S.: autorizada · rechazada · pendiente · cargada
    # ('cargada' = O.S. de carga manual, autorizó por fuera del panel). NULL = la
    # fila no pasó por el módulo de validaciones.
    validacion_estado: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    # Texto crudo que devolvió la O.S., sin normalizar. Para soporte.
    validacion_detalle: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # Traza de la conversación con el validador (mensaje enviado, respuesta cruda,
    # modo). Imprescindible cuando la O.S. discute una autorización. NULL en las
    # obras sociales de carga manual.
    validacion_respuesta: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    # Baja lógica desde el panel del prestador. La fila además pasa a `estado='X'`;
    # este flag distingue "el médico la borró" de "la O.S. la rechazó" (que también
    # queda en 'X' para no entrar nunca a la facturación).
    validacion_anulada: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    # Lo que el afiliado paga de su bolsillo. Sólo lo usan las O.S. que lo
    # descuentan del total (Boreal); ya viene descontado de `importe_total`.
    coseguro: Mapped[Decimal] = mapped_column(
        DECIMAL(14, 2), nullable=False, default=0, server_default="0"
    )
    # Orden/receta en PDF que adjunta el prestador (ruta relativa en uploads/).
    orden_path: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)


class DetalleDocumento(Base):
    """Documento digital de una prestación (orden, bono, ticket…). Una prestación puede tener
    varios; `posicion` es el orden en que salen en el PDF de la factura. `path` es relativo
    a uploads/ y se sirve siempre por el endpoint autorizado (`common/files.url_archivo`)."""
    __tablename__ = "detalle_facturacion_documento"
    __table_args__ = (Index("ix_detalle_doc_detalle", "detalle_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # BIGINT como `detalle_facturacion.id_detalle_prestaciones`: una FK exige el mismo tipo.
    detalle_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("detalle_facturacion.id_detalle_prestaciones", ondelete="CASCADE"), nullable=False
    )
    posicion: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    path: Mapped[str] = mapped_column(String(300), nullable=False)
    nombre_original: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Quién lo subió: el médico desde la integración o el Colegio desde facturación.
    origen: Mapped[str] = mapped_column(
        Enum("medico", "colegio", name="detalle_doc_origen_enum"), nullable=False, default="medico",
        server_default="medico",
    )
    subido_por: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


class FacturacionCMC(Base):
    """Tabla facturacion importada desde CMC (lotes de facturación cerrados). Solo lectura."""
    __tablename__ = "facturacion"

    id_prestaciones: Mapped[int] = mapped_column(Integer, primary_key=True)
    id_cliente: Mapped[Optional[int]] = mapped_column(Integer)
    tipo_factura: Mapped[Optional[str]] = mapped_column(String(10))
    nro_factura: Mapped[Optional[str]] = mapped_column(String(20))
    tipo_factura_2: Mapped[Optional[str]] = mapped_column(String(10))
    nro_factura_2: Mapped[Optional[str]] = mapped_column(String(20))
    tipo_factura_3: Mapped[Optional[str]] = mapped_column(String(10))
    nro_factura_3: Mapped[Optional[str]] = mapped_column(String(20))
    periodo: Mapped[Optional[str]] = mapped_column(String(6))
    cod_obr: Mapped[Optional[str]] = mapped_column(String(10))
    fecha: Mapped[Optional[datetime.date]] = mapped_column(Date)
    fecha_envio: Mapped[Optional[datetime.date]] = mapped_column(Date)
    fecha_recep: Mapped[Optional[datetime.date]] = mapped_column(Date)
    importe: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(14, 2))
    afip: Mapped[Optional[str]] = mapped_column(String(1))
    usuario: Mapped[Optional[str]] = mapped_column(String(30))
    # Fase COLEGIO del período: 'A' abierta / 'C' cerrada (liquidable). Los históricos
    # CMC usaban 'L'/'LC' (aceptados como cerrados por compatibilidad).
    estado: Mapped[Optional[str]] = mapped_column(String(2))
    # Fase MÉDICO del período: 'A' abierta (los médicos aún cargan) / 'C' cerrada.
    # La misma cabecera transita médico → colegio. Histórico → 'C'.
    estado_doctor: Mapped[str] = mapped_column(
        String(1), nullable=False, server_default="C"
    )
    created: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    # Path relativo (servido por /uploads) del comprobante de la factura, subido al
    # cerrar el período. Nullable — no todas las facturas tienen documento adjunto.
    documento_url: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    # Versión de la factura dentro del par (cod_obr, periodo). 1 = original; 2+ =
    # complementarias. A lo sumo una versión está abierta a la vez y es la de mayor
    # número. Ver `abrir_complemento` en el servicio. Histórico → 1.
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    # Quién/cuándo se creó esta cabecera (primera prestación cargada, o alta del
    # complemento) — a diferencia de `usuario`/`fecha`, que se pisan en el cierre y
    # de hecho ya funcionan como "cerrado por"/"fecha de cierre". NULL en filas
    # históricas anteriores a este campo (no hay forma confiable de reconstruirlo).
    creado_por: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    creado_en: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime, nullable=True)


class FacturacionArchivo(Base):
    """Un archivado de una factura: quién, cuándo y por qué. Con `desarchivado_en` en NULL
    el archivado sigue en pie. Ver `app/modules/facturacion/archivo.py`."""
    __tablename__ = "facturacion_archivo"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    factura_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    estado_doctor_anterior: Mapped[str] = mapped_column(String(1), nullable=False)
    motivo: Mapped[str] = mapped_column(String(255), nullable=False)
    archivado_por: Mapped[str] = mapped_column(String(30), nullable=False)
    archivado_en: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False)
    desarchivado_por: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    desarchivado_en: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime, nullable=True)


class FacturacionArchivoItem(Base):
    """Las prestaciones que tenía la factura al archivarla, y cómo estaban."""
    __tablename__ = "facturacion_archivo_item"

    archivo_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("facturacion_archivo.id"), primary_key=True
    )
    detalle_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, index=True)
    estado_anterior: Mapped[str] = mapped_column(String(1), nullable=False)


class PeriodoMedicoActual(Base):
    """Puntero del período abierto para carga de médicos. Reemplaza la tabla legacy
    `periodos_doctor` (deprecada). Es global con override por obra social:
    la fila con `obra_social_id = NULL` es el período global por defecto; las filas
    con `obra_social_id` (NRO_OBRASOCIAL) son overrides puntuales (ej. OS 151)."""
    __tablename__ = "periodo_medico_actual"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    obra_social_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    periodo: Mapped[str] = mapped_column(String(6), nullable=False)  # YYYYMM
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )


class Afiliado(Base):
    """Padrón de afiliados/pacientes. Identificador único; el nombre se desnormaliza en
    `detalle_facturacion.nom_ape_p` al cargar una prestación."""
    __tablename__ = "afiliado"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # DNI **o** nro de afiliado de la obra social (alfanumérico, admite separadores:
    # "1231233/00"). Se mantiene el nombre `dni` por compatibilidad con la API.
    # Ancho alineado con `detalle_facturacion.dni_p` (varchar 20), que es donde se copia.
    # Los dos son opcionales (al menos uno, lo exige la API): hay pacientes de los que
    # sólo se conoce el nombre, o sólo el número. Sin número, la carga elige al
    # afiliado por `id`. Ver scripts/prod_2026-10-06/01_afiliado_dni_nombre_opcionales.sql.
    dni: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, unique=True, index=True)
    nombre: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    usuario: Mapped[str] = mapped_column(String(30), nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )


class ExportPreset(Base):
    """Combinación de opciones guardada con un nombre para reusar: la configuración de la
    VISTA del listado (`tipo_documento='vista'`: orden, agrupación, filtros, columnas — el
    exportable sale como se ve) o, en los guardados anteriores, las del panel de exportar. Personal por
    `usuario` (NRO_SOCIO, mismo patrón sin FK que `Afiliado.usuario` /
    `DetalleFacturacionCMC.usuario`) — presets compartidos por todo el Colegio
    quedan afuera a propósito hasta que alguien los pida."""
    __tablename__ = "export_preset"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    usuario: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    nombre: Mapped[str] = mapped_column(String(120), nullable=False)
    # "vista" | "detalle" (histórico) | "caratula" — un preset de carátula no tiene sentido
    # aplicarlo al detalle (agrupación/columnas no existen ahí) y viceversa.
    tipo_documento: Mapped[str] = mapped_column(String(20), nullable=False)
    opciones: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
