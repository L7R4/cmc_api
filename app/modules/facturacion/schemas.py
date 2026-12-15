import datetime
from decimal import Decimal
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from app.modules.medicos.schemas import MedicoEspecialidadOut

# ── Tipos literales ──────────────────────────────────────────────────────────
TipoCalculo = Literal["A", "M"]


# ── Autocomplete de médicos ───────────────────────────────────────────────────
class MedicoBuscarOut(BaseModel):
    cod: str
    nombre: str
    matricula: Optional[int] = None
    categoria: Optional[str] = None
    condicion_impositiva: Optional[str] = None
    # `/medicos` devuelve médicos Y clínicas (misma tabla listado_medico). Este flag
    # permite al front distinguirlos en un solo pedido: True → es una clínica/organización
    # (payee que cobra, requiere médico ejecutor); False → médico real.
    es_organizacion: bool = False
    especialidades: list[MedicoEspecialidadOut] = Field(default_factory=list)


# ── Autocomplete de clínicas/organizaciones ───────────────────────────────────
class ClinicaBuscarOut(BaseModel):
    """Misma tabla `listado_medico` que los médicos, filtrada por
    `es_organizacion=1`. `cod` = NRO_SOCIO — se envía en `PrestacionItem.cod_medico`
    (junto con el médico en `cod_medico_ejecutor`) y el backend lo baja a `cod_clinica`."""
    cod: int
    nombre: str
    documento: Optional[str] = None
    cuit: Optional[str] = None
    localidad: Optional[str] = None


class ClinicaUpdate(BaseModel):
    """Edición (lápiz de la carga): por ahora sólo el nombre."""
    nombre: str = Field(..., min_length=1, max_length=40)

    @field_validator("nombre", mode="before")
    @classmethod
    def _normalizar(cls, v):
        return v.strip().upper() if isinstance(v, str) else v


class ClinicaCreate(BaseModel):
    """Alta rápida: solo el nombre. El resto de `listado_medico` queda en su
    server_default; `es_organizacion` se fuerza a True y `NRO_SOCIO` se genera en el
    service (ver `crear_clinica`)."""
    nombre: str = Field(..., min_length=1, max_length=40)  # NOMBRE es VARCHAR(40)

    @field_validator("nombre", mode="before")
    @classmethod
    def _normalizar(cls, v):
        # Mayúsculas para consistencia con el resto de la tabla (todo en mayúsculas) y
        # con lo que ya fuerza el input del front.
        return v.strip().upper() if isinstance(v, str) else v


class EspecialidadSimpleOut(BaseModel):
    id: int
    nombre: Optional[str] = None


class CodigoHabilitadoOut(BaseModel):
    codigo: str
    descripcion: str
    categoria: Optional[str] = None
    complejidad: Optional[str] = None
    # Especialidad(es) DEL MÉDICO que habilitan este código — vacía si entra por
    # excepción individual o por "sin restricción de especialidad" (no por especialidad).
    especialidades: list[EspecialidadSimpleOut] = Field(default_factory=list)

    class Config:
        from_attributes = True


# ── Afiliados ────────────────────────────────────────────────────────────────
class AfiliadoCreate(BaseModel):
    # El campo se sigue llamando `dni` por compatibilidad, pero identifica al paciente
    # por DNI **o** por nro de afiliado de la obra social, que es alfanumérico y puede
    # llevar separadores (ej. "1231233/00"). Por eso no se valida como sólo dígitos.
    # Los dos son opcionales, pero tiene que venir al menos uno.
    dni: Optional[str] = Field(None, min_length=4, max_length=20, pattern=r"^[A-Za-z0-9./\-]+$")
    nombre: Optional[str] = Field(None, min_length=1, max_length=100)

    @field_validator("dni", "nombre", mode="before")
    @classmethod
    def _limpiar(cls, v):
        # Espacios accidentales del pegado/tipeo del operador; el resto se conserva tal
        # cual (no se normalizan separadores para no crear duplicados del mismo padrón).
        # Vacío = no informado.
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v

    @model_validator(mode="after")
    def _al_menos_uno(self):
        if not self.dni and not self.nombre:
            raise ValueError("Cargá el nombre o el número del afiliado.")
        return self


class AfiliadoUpdate(AfiliadoCreate):
    """Edición (lápiz de la carga): mismos campos y reglas que el alta."""


class AfiliadoRead(BaseModel):
    id: int
    dni: Optional[str] = None
    nombre: Optional[str] = None
    usuario: str
    created_at: datetime.datetime

    class Config:
        from_attributes = True


class AfiliadoEditado(AfiliadoRead):
    """Respuesta de la edición: el afiliado y cuántas prestaciones de facturas abiertas
    se corrigieron con él."""
    prestaciones_actualizadas: int = 0


# ── Prestaciones — request ───────────────────────────────────────────────────
class PrestacionItem(BaseModel):
    """Un prestador individual (cirujano o ayudante).

    `periodo` no se envía: lo asigna el backend. El nombre del paciente tampoco: se
    obtiene del padrón `afiliado` por `dni_paciente`.
    """
    # PRESTADOR seleccionado en el formulario. NRO_SOCIO de un médico o de una clínica
    # (listado_medico con es_organizacion=1, vía autocomplete /clinicas). NO es
    # necesariamente lo que se guarda en `detalle_facturacion.cod_med`: si es una
    # clínica, la clínica baja a `cod_clinica` y el que queda en `cod_med` es el
    # ejecutor — el médico es siempre quien cobra. Ver `service.resolver_prestador`.
    cod_medico: str

    # Médico EJECUTOR — obligatorio cuando `cod_medico` es una clínica. Es el que
    # termina persistido en `cod_med`: cobra Y determina el precio (por su especialidad).
    # Se ignora (o debe repetir a `cod_medico`) cuando el prestador ya es un médico.
    # La columna `cod_med_ejecutor` NO se escribe: este campo es sólo la señal de entrada.
    cod_medico_ejecutor: Optional[str] = None

    # Paciente. `afiliado_id` (el elegido del padrón) gana: de ahí salen número y
    # nombre, y es la única forma de elegir uno cargado sin número. Si no viene, por
    # `dni_paciente` contra el padrón, como siempre. `nombre_paciente` sólo se usa sin
    # ninguno de los dos (ej. replicar una fila vieja que tenía sólo el nombre).
    afiliado_id: Optional[int] = None
    dni_paciente: Optional[str] = None
    nombre_paciente: Optional[str] = Field(None, max_length=100)

    # Servicio
    # Opcional: en cargas por `cantidad` (equipo/lote) el operador no puede asignarle
    # una fecha distinta a cada unidad. Si no viene, se guarda NULL y el precio se
    # cotiza con la fecha de HOY (el valor vigente más actualizado), ver
    # `service.fecha_para_precio`.
    fecha_practica: Optional[datetime.date] = None
    # Obligatoria sólo en las O.S. de `service.OBRAS_CON_FECHA_PRESCRIPCION` (422 si falta);
    # en el resto se ignora y se guarda NULL.
    fecha_prescripcion: Optional[datetime.date] = None
    # Clínica donde se hizo la prestación, cuando `cod_medico` es un MÉDICO que factura
    # por sí mismo (la clínica es sólo el ámbito). Fuerza `tipo="Honorarios individuales"`
    # — no es un sanatorio, aunque comparta la marca `tipo_orden='S'`. Debe ser una
    # organización (`es_organizacion=1`) o se rechaza con 422.
    # Si `cod_medico` ya es una clínica (caso sanatorio), este campo se IGNORA: la
    # clínica se toma de `cod_medico`.
    cod_clinica: Optional[int] = None
    autorizacion: Optional[str] = Field(None, max_length=30)  # nro de autorización de la OS

    # Prestación
    cod_nomenclador: str
    # Vía quirúrgica: T = tradicional (default), L = laparoscópica. Solo afecta el
    # precio de códigos cuyo Honorarios use un galeno de cirugía adulto/infantil
    # (ver app/modules/nomenclador/service_vias.py); en modo manual es solo dato.
    via: Optional[Literal["T", "L"]] = None
    cantidad: int = Field(1, ge=1)
    sesion: int = Field(1, ge=1)

    # Montos — el concepto en >0 es el que se factura (médico/gastos/ayudante implícito).
    # Automático: el backend toma el valor del lookup para cada concepto marcado en >0.
    # Manual: se guardan los montos enviados tal cual.
    # Excepción: bajo clínica (tipo_orden='S'), código de categoría 'Honorarios
    # individuales' y `tipo_calculo="A"`, `gastos` se fuerza a 0 — los factura la clínica.
    tipo_calculo: TipoCalculo = "A"
    honorarios: Optional[Decimal] = None
    gastos: Optional[Decimal] = None
    ayudante: Optional[Decimal] = None
    porcentaje: int = Field(100, ge=1)

    # Importe que el afiliado paga de su bolsillo; se descuenta del total. None = usar
    # el sugerido por el Valor del código (ver PrecioResponse.coseguro); un número,
    # incluido 0, es lo que decidió el operador. No se escala por `porcentaje`.
    # Sólo aplica a la fila principal — las de ayudante del equipo van en 0.
    coseguro: Optional[Decimal] = Field(None, ge=0)

    # Sólo cuando el código se carga SIN PRECIO (todo en $0): qué conceptos se
    # cotizarán al revalorizar, porque con montos en 0 no se puede deducir de ellos.
    # H = honorarios, G = gastos, A = ayudante. None → "HG" (o "H" para el pediatra).
    concepto_sin_precio: Optional[Literal["H", "G", "HG", "A"]] = None

    # Vínculo a la fila del médico (cabeza del equipo) cuando el ayudante se carga aparte.
    grupo_equipo_id: Optional[int] = None

    # Rol del integrante dentro del equipo. None = comportamiento histórico (el rol se
    # infiere del concepto en >0: honorarios→médico, ayudante→ayudante). "pediatra"
    # fuerza tpo_funcion='P', coseguro 0 y lo saca de la elección de cabeza (el cirujano
    # manda, aunque el pediatra también cobre honorarios — pero de su PROPIO código,
    # distinto al del cirujano). Ver `service.CODIGOS_CON_PEDIATRA`. "ayudante" lo marca
    # como ayudante aunque la fila quede en $0 (código sin precio o ayudantía en 0):
    # tpo_funcion='A', coseguro 0, cotiza con el cirujano y nunca queda de cabeza.
    rol: Optional[Literal["pediatra", "ayudante"]] = None


class PrestacionesCreate(BaseModel):
    """Payload del POST /facturacion/prestaciones.

    1 ítem = carga individual. N ítems = equipo quirúrgico (misma transacción).
    """
    obra_social: str                      # cod_obra_social
    # Período destino (YYYYMM) — SOLO carga del colegio. None = automático (último
    # período cerrado + 1). Se envía cuando el operador usa "editar período" para saltar
    # meses sin movimiento (ej. última cerrada abril, sin mayo → cargar directo junio).
    # Debe ser >= el automático; un período ya cerrado se rechaza (usar complemento).
    # En la carga del médico este campo se ignora (el período sale del puntero).
    periodo: Optional[str] = Field(None, pattern=r"^\d{6}$")
    prestaciones: list[PrestacionItem] = Field(..., min_length=1)


class PrestacionesComplementariaCreate(BaseModel):
    """Payload de POST /facturacion/prestaciones-complementaria.

    A diferencia de `PrestacionesCreate`, la cabecera (factura complementaria) YA
    existe — se creó explícitamente con `POST /facturas/complemento` y se referencia
    acá por su `factura_id` (`id_prestaciones`), no se infiere por obra_social+período.
    `obra_social` y `periodo` se toman de la factura, no se envían.
    """
    factura_id: int
    prestaciones: list[PrestacionItem] = Field(..., min_length=1)


class PrestacionUpdate(BaseModel):
    """PATCH — todos los campos opcionales. No se puede cambiar nro_orden. Si se
    envía dni_paciente, se relee el nombre del padrón.

    Cambiar `cod_obra_social` y/o `periodo` MUEVE la fila a otra cabecera
    `facturacion` (la identifican cod_obr+periodo+version) — no son campos sueltos:
    el destino no puede estar cerrado, la fila se re-cotiza (precio/tipo/nomenclador_id
    son scoped por OS) y se re-etiqueta con la versión del destino. Ver
    `editar_prestacion` en el service — mismo movimiento que
    `POST /prestaciones/mover-periodo`, pero a cualquier OS/período, no solo el
    adyacente."""
    # Mismo trío que en la carga: `cod_medico` es el prestador seleccionado (médico o
    # clínica), `cod_medico_ejecutor` el médico cuando el prestador es una clínica, y
    # `cod_clinica` el ámbito cuando el prestador es un médico. El backend los reparte en
    # cod_med / cod_clinica / tipo_orden / tipo. Los campos que no se envían se toman de
    # la fila (se reconstruye la selección original y se revalida). Enviar
    # `cod_clinica: null` explícito saca la clínica.
    cod_medico: Optional[str] = None
    cod_medico_ejecutor: Optional[str] = None
    cod_clinica: Optional[int] = None
    cod_obra_social: Optional[str] = None
    periodo: Optional[str] = Field(None, pattern=r"^\d{6}$")
    # Ver `PrestacionItem.afiliado_id`: si viene, gana sobre `dni_paciente`.
    afiliado_id: Optional[int] = None
    dni_paciente: Optional[str] = None
    fecha_practica: Optional[datetime.date] = None
    # Ver `PrestacionItem.fecha_prescripcion`. Si no viene se conserva la de la fila; en una
    # O.S. que la exige, la fila no puede quedar sin ella.
    fecha_prescripcion: Optional[datetime.date] = None
    autorizacion: Optional[str] = Field(None, max_length=30)
    cod_nomenclador: Optional[str] = None
    via: Optional[Literal["T", "L"]] = None
    cantidad: Optional[int] = Field(None, ge=1)
    sesion: Optional[int] = Field(None, ge=1)
    tipo_calculo: Optional[TipoCalculo] = None
    honorarios: Optional[Decimal] = None
    gastos: Optional[Decimal] = None
    ayudante: Optional[Decimal] = None
    porcentaje: Optional[int] = Field(None, ge=1)
    coseguro: Optional[Decimal] = Field(None, ge=0)
    grupo_equipo_id: Optional[int] = None
    # Mismo campo que en PrestacionItem — None = no lo toca (se preserva el rol actual
    # de la fila). Ver la nota ahí y `service.editar_prestacion`.
    rol: Optional[Literal["pediatra", "ayudante"]] = None


class PrestacionesRevisadoUpdate(BaseModel):
    """PATCH /prestaciones/revisado — actualización batch del checkbox de auditoría."""
    marcados: list[int] = Field(default_factory=list)
    desmarcados: list[int] = Field(default_factory=list)

    @field_validator("marcados", "desmarcados")
    @classmethod
    def ids_positivos(cls, ids: list[int]) -> list[int]:
        if any(prestacion_id <= 0 for prestacion_id in ids):
            raise ValueError("Los IDs de prestación deben ser positivos")
        return ids

    @model_validator(mode="after")
    def grupos_validos(self):
        marcados = set(self.marcados)
        desmarcados = set(self.desmarcados)
        if not marcados and not desmarcados:
            raise ValueError("Debe enviar al menos una prestación marcada o desmarcada")
        if len(marcados) != len(self.marcados) or len(desmarcados) != len(self.desmarcados):
            raise ValueError("No se permiten IDs repetidos")
        if marcados & desmarcados:
            raise ValueError("Un ID no puede estar marcado y desmarcado a la vez")
        return self


class MoverPeriodoPayload(BaseModel):
    """Mueve un conjunto de prestaciones al período siguiente o anterior.
    Todas deben pertenecer a la misma OS y período origen."""
    cod_obra: str
    periodo_origen: str               # "YYYYMM"
    ids: list[int] = Field(..., min_length=1)   # id_detalle_prestaciones (PK)
    direccion: Literal["siguiente", "anterior"]


# ── Respuestas ───────────────────────────────────────────────────────────────
class PeriodoActivoResponse(BaseModel):
    cod_obra: str
    periodo: str        # "YYYYMM"
    periodo_label: str  # "Mayo 2026"
    # Versión de la factura de ese período. 1 = fresca/original (siempre el caso en
    # /periodo-activo y /periodo-medico); > 1 en /periodo-colegio si el período
    # devuelto corresponde a un complemento abierto en vez de una cabecera nueva.
    version: int = 1
    es_complemento: bool = False
    # Sólo /periodo-activo: períodos anteriores en los que igual se puede cargar (factura
    # abierta, p. ej. reabierta, o archivada).
    periodos_atrasados: list[str] = []


class PrecioResponse(BaseModel):
    honorarios: Decimal
    gastos: Decimal
    ayudante: Decimal
    descripcion: str
    fuente: str                        # "nm_historial_precio_codigo"
    complejidad: Optional[str] = None  # informativo
    nivel: Optional[int] = None        # informativo
    snapshot: Optional[list[dict]] = None  # componentes del lookup
    admitido: bool
    motivo: Optional[str] = None       # si admitido=False
    # True → código por presupuesto: H/G/A vienen en 0; el monto lo carga el
    # operador a mano (lo informa la OS). Ver _montos_de_item.
    por_presupuesto: bool = False
    # True → la práctica necesita autorización previa de la obra social. El front lo usa
    # para pedir el nro de autorización; cuando carga el médico, el backend lo exige.
    requiere_autorizacion: bool = False
    # Máximo de ayudantes admitidos para este código+OS (informativo, para que el front
    # limite el armado del equipo). NULL/0 = no lleva ayudantes.
    cantidad_ayudantes: Optional[int] = None
    # True → este código admite sumar un pediatra al equipo (parto/cesárea). El front lo
    # usa para mostrar "Agregar pediatra"; la lista de códigos vive en el backend
    # (`service.CODIGOS_CON_PEDIATRA`) para no duplicar la regla de negocio en el cliente.
    admite_pediatra: bool = False
    # Vía cotizada (T=tradicional, L=laparoscópica) y, si L, el nivel de galeno
    # efectivamente usado (ver app/modules/nomenclador/service_vias.py).
    via: str = "T"
    nivel_cotizado: Optional[int] = None
    # True → el código admite vía laparoscópica (galeno de cirugía adulto/infantil, fuera del
    # nivel tope). El front decide con esto si ofrece elegir la vía, en vez de mirar la
    # categoría del código (que está mal cargada en parte del catálogo). En las ramas
    # "no admitido" viene False.
    admite_laparoscopia: bool = False
    # Coseguro sugerido desde el Valor del código — el operador lo puede editar al
    # cargar la prestación (ver PrestacionItem.coseguro).
    coseguro: Decimal = Decimal("0")
    # True → el código está dado de alta en la O.S. pero sin precio vigente y
    # `CARGA_SIN_PRECIO` deja cargarlo en $0: la prestación queda "sin valorizar"
    # hasta que se cargue el precio y se revalorice (ver revalorizar.py).
    sin_precio: bool = False
    # True → el código exige documentación digital en esta obra social (ver `documentacion.py`).
    requiere_documentacion: bool = False
    # De dónde sale el precio, para la etiqueta del cotizador: origen de la variante
    # ('NN' | 'NE') y cómo se calculan los honorarios — 'fijo' o 'calculable' con
    # su galeno (nombre y nivel, si es nivelado).
    origen: Optional[str] = None
    tipo_valor: Optional[Literal["fijo", "calculable"]] = None
    # `tipo` que le da al código su categoría en la OS (ver `tipo_de_categoria`), sin
    # contar el que fuerza la clínica. El front habilita ayudantes siempre que sea
    # 'Honorarios individuales' o 'Sanatorio'. En las ramas "no admitido" viene None.
    tipo_codigo: Optional[str] = None
    galeno_nombre: Optional[str] = None
    galeno_nivel: Optional[int] = None


class AutorizacionExistente(BaseModel):
    """Un período de la O.S. donde ya hay prestaciones con ese Nº de autorización."""
    periodo: str
    version: int
    cantidad: int
    # Estado de la cabecera de esa versión ('A' abierta); None si no hay cabecera.
    estado_factura: Optional[str] = None


class PrestacionRead(BaseModel):
    id: int = Field(..., alias="id_detalle_prestaciones")
    periodo: str
    # Versión de la factura en la que está la fila: 1 = original, >1 = complementaria.
    # Con esto el formulario de edición sabe que no debe ofrecer el período.
    version: Optional[int] = None
    # El MÉDICO que cobra — siempre un médico real, aun bajo clínica (la clínica va en
    # `cod_clinica`). Para precargar el formulario de edición: si viene `cod_clinica`,
    # el selector de prestador va con la clínica y éste es el "médico ejecutor".
    cod_medico: str = Field(..., alias="cod_med")
    # LEGACY: sólo tiene valor en filas cargadas antes del 2026-07-31. Hoy el ejecutor
    # es `cod_medico` y esta columna queda NULL.
    cod_medico_ejecutor: Optional[str] = Field(None, alias="cod_med_ejecutor")
    # Legacy, co-propiedad con CMC: igual al PK (id_detalle_prestaciones) para las
    # cargas nuevas — ya no es un identificador propio, se mantiene solo porque
    # liquidación (nro_orden_cmc) y lotes todavía lo leen para mostrar.
    nro_orden: Optional[str] = None
    cod_obra_social: Optional[str] = Field(None, alias="cod_obr")
    # Resuelto en batch contra `obras_sociales` (NRO_OBRASOCIAL) — no viene del ORM.
    nombre_obra_social: Optional[str] = None
    cod_nomenclador: Optional[str] = Field(None, alias="cod_nom")
    # Descripción del nomenclador, resuelta en batch contra `nm_nomenclador` por
    # `nomenclador_id` — no viene del ORM. `None` en filas legacy sin `nomenclador_id`
    # (código que ya no existe en el catálogo).
    descripcion: Optional[str] = None
    via: Optional[str] = None
    tipo: Optional[str] = None
    # Badge "Medico" | "Ayudante" | "Gastos" | "Pediatra" según `tpo_funcion` y, en su
    # ausencia, qué monto está en >0 (ver `_derivar_tipo_prestador`). Lo puebla
    # `_to_prestacion_read_list` (así que sí viene en `listar_prestaciones` y en el
    # `grupo` de cada prestación) y `obtener_prestacion`. Identifica cuál integrante del
    # equipo es la cabecera ("Medico") sin tener que interpretar el código legacy
    # `tpo_funcion` (H/HG/G/A/P).
    tipo_prestador: Optional[str] = None
    grupo_equipo_id: Optional[int] = None
    sesion: Optional[int] = None
    cantidad: Optional[int] = None
    honorarios: Optional[Decimal] = None
    gastos: Optional[Decimal] = None
    ayudante: Optional[Decimal] = None
    importe_total: Optional[Decimal] = None
    coseguro: Optional[Decimal] = None
    estado: Optional[str] = None
    origen_carga: Optional[str] = None  # 'medico' | 'colegio'
    fecha_practica: Optional[datetime.date] = None
    fecha_prescripcion: Optional[datetime.date] = None
    dni_paciente: Optional[str] = Field(None, alias="dni_p")
    nombre_paciente: Optional[str] = Field(None, alias="nom_ape_p")
    revisado: bool = False
    autorizacion: Optional[str] = None
    # Conceptos pendientes de una prestación cargada en $0 por falta de precio
    # ("H"/"G"/"A"); None = valorizada. El listado lo muestra como "Sin valorizar".
    sin_valorizar: Optional[str] = None
    # Fecha de CARGA (columna `created`) — es el criterio de orden de los listados: el
    # ID autoincremental no sirve porque las importaciones de CMC intercalan rangos.
    # Optional aunque la columna sea NOT NULL: un zero-date legacy ('0000-00-00')
    # vuelve como string desde el driver y no tiene que reventar el response.
    created_at: Optional[datetime.datetime] = Field(None, alias="created")
    # NRO_SOCIO de quien cargó la prestación. Ya se persistía; nunca se exponía.
    usuario: Optional[str] = None
    # Campos necesarios para precargar el formulario de edición (no se usaban en el
    # listado hasta ahora, pero ya se guardan al crear/editar la prestación).
    # Clínica bajo la que se ejecutó (NRO_SOCIO de la organización); None = el médico
    # factura por sí mismo. `nombre_clinica` se resuelve en batch, no viene del ORM.
    cod_clinica: Optional[int] = None
    nombre_clinica: Optional[str] = None
    # Marca legacy: 'S' si hubo clínica (sea prestador o ámbito), None si no. NO sirve
    # para distinguir sanatorio de ámbito — para eso está `tipo`.
    tipo_orden: Optional[str] = None
    tipo_calculo: Optional[str] = Field(None, alias="manual")   # "A" | "M"
    porcentaje: Optional[int] = Field(None, alias="porc")
    # Integrantes del equipo (mismo `grupo_equipo_id`) DISTINTOS de esta prestación —
    # ayudantes / gastos / cabeza. Cada uno es un `PrestacionRead` completo. Se puebla solo
    # en `GET /prestaciones/{id}`; en los ítems anidados queda None (sin recursión).
    # `[]` cuando la prestación no pertenece a un equipo. Sirve para que el front, al
    # editar, cargue toda la información del grupo que participó.
    grupo: Optional[list["PrestacionRead"]] = None

    # cod_med/nro_orden/cod_obr (y otros) son columnas enteras en la DB legacy pero
    # se exponen como string en la API → coercionar int→str al leer del ORM.
    @field_validator(
        "cod_medico", "cod_medico_ejecutor", "nro_orden", "cod_obra_social",
        "cod_nomenclador", "dni_paciente", mode="before",
    )
    @classmethod
    def _num_to_str(cls, v):
        return str(v) if v is not None else v

    @field_validator("created_at", "fecha_practica", "fecha_prescripcion", mode="before")
    @classmethod
    def _zero_date_to_none(cls, v):
        # MySQL puede devolver zero-dates ('0000-00-00') que no son fechas válidas.
        if isinstance(v, str) and v.startswith("0000-00-00"):
            return None
        return v

    class Config:
        from_attributes = True
        populate_by_name = True


PrestacionRead.model_rebuild()  # resuelve la auto-referencia de `grupo`


class GuardadoResponse(BaseModel):
    """Respuesta del POST — aplica a 1 o N filas."""
    ids: list[int]
    importe_total: Decimal
    periodo: Optional[str] = None   # período (YYYYMM) donde efectivamente se guardó


class MoverPeriodoResponse(BaseModel):
    ids_movidos: list[int]
    periodo_destino: str


# ── Cierre de período ─────────────────────────────────────────────────────────
# NOTA: POST /cierre es multipart/form-data (cod_obra/periodo van como Form fields,
# el comprobante como File) — no tiene un schema de request Pydantic, ver routes.py.
class CierrePreviewResponse(BaseModel):
    cod_obra: str
    periodo: str
    cantidad: int
    importe_total: Decimal
    cerrado: bool   # True si la última versión ya está cerrada para esa OS+período
    sin_valorizar: int = 0  # prestaciones cargadas en $0 por falta de precio
    # Con documentación digital no se cierra con prestaciones sin auditar.
    documentacion_digital: bool = False
    sin_auditar: int = 0


class CierreResponse(BaseModel):
    id_factura: int
    cod_obra: str
    periodo: str
    cantidad: int
    importe_total: Decimal
    documento_url: Optional[str] = None
    nro_factura: Optional[str] = None
    tipo_factura: Optional[str] = None


# ── Factura complementaria (nueva versión de un período+OS ya cerrado) ───────
class ComplementoCreate(BaseModel):
    cod_obra: str
    periodo: str   # "YYYYMM"


# ── Facturas / períodos (cabeceras de `facturacion`) ─────────────────────────
class FacturaRead(BaseModel):
    """Cabecera de `facturacion` — todos los campos de la fila."""
    id_prestaciones: int
    id_cliente: Optional[int] = None
    tipo_factura: Optional[str] = None
    nro_factura: Optional[str] = None
    tipo_factura_2: Optional[str] = None
    nro_factura_2: Optional[str] = None
    tipo_factura_3: Optional[str] = None
    nro_factura_3: Optional[str] = None
    periodo: Optional[str] = None
    periodo_label: Optional[str] = None
    cod_obr: Optional[str] = None
    fecha: Optional[datetime.date] = None
    fecha_envio: Optional[datetime.date] = None
    fecha_recep: Optional[datetime.date] = None
    importe: Optional[Decimal] = None
    afip: Optional[str] = None
    usuario: Optional[str] = None           # NRO_SOCIO de quien creó/cerró la cabecera
    usuario_nombre: Optional[str] = None    # NOMBRE resuelto contra ListadoMedico (batch, no persistido)
    estado: Optional[str] = None            # fase colegio: 'A' abierta / 'C' cerrada
    estado_doctor: Optional[str] = None     # fase médico:  'A' abierta / 'C' cerrada
    created: Optional[datetime.datetime] = None
    documento_url: Optional[str] = None     # comprobante subido al cerrar (si lo hay)
    version: int = 1                        # 1 = original; 2+ = facturas complementarias
    # Quién/cuándo se creó esta cabecera (primera prestación cargada, o alta del
    # complemento) — distinto de `usuario`/`created`, que se pisan en el cierre y
    # de hecho ya funcionan como "cerrado por"/"fecha de cierre". NULL en filas
    # históricas anteriores a este campo.
    creado_por: Optional[str] = None
    creado_en: Optional[datetime.datetime] = None
    creado_por_nombre: Optional[str] = None  # NOMBRE resuelto contra ListadoMedico (batch, no persistido)
    nombre_obra_social: Optional[str] = None  # resuelto contra obras_sociales (batch, no persistido)
    # Visibilidad para el médico: true si hay al menos una fila de
    # detalle_facturacion publicada para este cod_obr+periodo (cualquier
    # versión). No es una columna de `facturacion` — se estampa después de
    # `model_validate()`, igual que `usuario_nombre`/`creado_por_nombre`.
    publicado: bool = False

    @field_validator("cod_obr", mode="before")
    @classmethod
    def _num_to_str(cls, v):
        return str(v) if v is not None else v

    @field_validator("fecha", "fecha_envio", "fecha_recep", "created", "creado_en", mode="before")
    @classmethod
    def _zero_date_to_none(cls, v):
        # MySQL puede devolver zero-dates ('0000-00-00') que no son fechas válidas.
        if isinstance(v, str) and v.startswith("0000-00-00"):
            return None
        return v

    class Config:
        from_attributes = True


class PublicarPeriodoPayload(BaseModel):
    """PATCH /facturas/publicado — publica o despublica en bloque una OS+período."""
    cod_obra: str
    periodo: str = Field(..., min_length=6, max_length=6)
    publicado: bool


class PublicarPeriodoResponse(BaseModel):
    cod_obra: str
    periodo: str
    publicado: bool
    filas_actualizadas: int


class PeriodoPropioOut(BaseModel):
    """GET /periodos-propios — selector de "Mi recepción": períodos donde el
    médico logueado tiene al menos una prestación publicada."""
    periodo: str
    periodo_label: str


# ── Períodos médico / colegio ────────────────────────────────────────────────
class CierreDoctorPayload(BaseModel):
    cod_obra: str
    periodo: str   # "YYYYMM"


class CierreDoctorResponse(BaseModel):
    cod_obra: str
    periodo: str
    estado_doctor: str
    # Si el puntero de médicos apuntaba al período cerrado, se avanza y acá viene el
    # nuevo período donde los médicos cargan; None si el puntero no estaba ahí.
    periodo_medico_nuevo: Optional[str] = None


class AvanzarPeriodoMedicoPayload(BaseModel):
    # None → avanza el período global; con valor → override de esa OS.
    cod_obra: Optional[str] = None


class AvanzarPeriodoMedicoResponse(BaseModel):
    alcance: str           # "global" o el cod_obra
    periodo_saliente: str
    periodo_nuevo: str
    cabeceras_cerradas: int


class PeriodoMedicoAvanceItem(BaseModel):
    obra_social_id: Optional[int] = None  # None = puntero global
    periodo_saliente: str
    periodo_nuevo: str
    cabeceras_cerradas: int


class CerrarPeriodosVencidosResponse(BaseModel):
    """Response de POST /periodo-medico/cerrar-vencidos (disparado por el cron)."""
    os_avanzadas: int
    cabeceras_cerradas: int
    detalle: list[PeriodoMedicoAvanceItem] = Field(default_factory=list)


class SetPeriodoMedicoPayload(BaseModel):
    # None → fija el puntero global; con valor → el puntero de esa OS.
    cod_obra: Optional[str] = None
    periodo: str = Field(..., pattern=r"^\d{6}$", description="YYYYMM")


class SetPeriodoMedicoResponse(BaseModel):
    alcance: str           # "global" o el cod_obra
    periodo: str


class PeriodoMedicoPunteroOut(BaseModel):
    obra_social_id: Optional[int] = None  # None = global
    obra_social: Optional[str] = None
    es_global: bool
    periodo: str
    periodo_label: str
    updated_at: datetime.datetime


# ── Detalle de factura agrupado por prestador ────────────────────────────────
class PrestacionFacturaDetalleOut(BaseModel):
    id: int
    periodo: str
    autorizacion: Optional[str] = None
    fecha_practica: Optional[datetime.date] = None   # fecha de la prestación (no de carga)
    fecha_prescripcion: Optional[datetime.date] = None  # sólo O.S. 426 / 271
    created: Optional[datetime.datetime] = None      # fecha/hora de CARGA (columna `created`)
    codigo: Optional[str] = None                     # cod_nom
    nro_afiliado: Optional[str] = None                # dni_p
    nombre_paciente: Optional[str] = None             # nom_ape_p
    # Médico ejecutor — LEGACY, sólo en filas viejas (hoy el ejecutor es el cod_medico
    # del grupo, que es siempre el médico que cobra).
    cod_medico_ejecutor: Optional[str] = None
    nombre_ejecutor: Optional[str] = None
    # Clínica donde se hizo la prestación (prestador o ámbito); None si no hubo.
    cod_clinica: Optional[int] = None
    nombre_clinica: Optional[str] = None
    tipo_orden: Optional[str] = None                 # marca legacy 'S'; discrimina `tipo`
    cantidad: Optional[int] = None
    sesion: Optional[int] = None
    porcentaje: Optional[int] = None                 # porc
    honorarios: Optional[Decimal] = None
    gastos: Optional[Decimal] = None
    # Monto del ayudante (columna `ayudante`): en las filas de ayudante es lo que cobra,
    # con honorarios/gastos en 0. El listado lo muestra en la columna Honorarios.
    ayudante: Optional[Decimal] = None
    coseguro: Optional[Decimal] = None
    tipo_prestador: Optional[str] = None             # badge: Medico | Ayudante | Gastos
    subtotal: Optional[Decimal] = None               # importe_total
    tipo: Optional[str] = None                       # badge: Consulta | Practica | Honorarios individuales | Sanatorio
    revisado: bool = False
    estado: Optional[str] = None
    # Vínculo ayudante/gastos → fila del médico cabeza de equipo (grupo_equipo_id ==
    # su propio id). None si la prestación no tiene equipo quirúrgico asociado.
    grupo_equipo_id: Optional[int] = None
    id_especialidad: Optional[int] = None
    especialidad_nombre: Optional[str] = None
    # Documentación digital (sólo con la obra social habilitada): si el código la exige y
    # cuántos archivos tiene. El detalle de cada archivo se pide aparte.
    requiere_documentacion: bool = False
    documentos_count: int = 0

    # codigo/nro_afiliado son columnas enteras en filas legacy → coercionar a string.
    @field_validator("codigo", "nro_afiliado", mode="before")
    @classmethod
    def _num_to_str(cls, v):
        return str(v) if v is not None else v

    @field_validator("fecha_practica", "fecha_prescripcion", "created", mode="before")
    @classmethod
    def _zero_date_to_none(cls, v):
        # MySQL puede devolver zero-dates ('0000-00-00') que no son fechas válidas.
        if isinstance(v, str) and v.startswith("0000-00-00"):
            return None
        return v


class DocumentoPrestacionOut(BaseModel):
    """Un archivo de la documentación digital de una prestación."""
    id: int
    nombre: str
    # Pide token: se abre con `abrirAdjunto()`.
    url: Optional[str] = None
    content_type: str
    size: int
    origen: Literal["medico", "colegio"]
    posicion: int = 0
    created_at: Optional[datetime.datetime] = None


class DocumentosOrdenIn(BaseModel):
    """El orden nuevo: los ids de TODOS los documentos de la prestación."""
    ids: list[int] = Field(..., min_length=1)


class PrestadorFacturaGrupoOut(BaseModel):
    cod_medico: str                                  # el médico que cobra
    nombre: Optional[str] = None
    matricula: Optional[int] = None
    # LEGACY: True sólo en grupos históricos donde el payee era una organización. Con el
    # modelo actual el payee es siempre un médico → la clínica se informa por prestación.
    pago_a_clinica: bool = False
    cantidad_prestaciones: int
    total_cantidad: int
    total_honorarios: Decimal
    total_gastos: Decimal
    total_subtotal: Decimal
    prestaciones: list[PrestacionFacturaDetalleOut]

    @field_validator("cod_medico", mode="before")
    @classmethod
    def _num_to_str(cls, v):
        return str(v) if v is not None else v


class ArchivadoOut(BaseModel):
    """Quién, cuándo y por qué se archivó una factura."""
    motivo: str
    archivado_por: str
    archivado_en: datetime.datetime


class MotivoIn(BaseModel):
    motivo: str = Field(..., max_length=255)


class AccionesFacturaOut(BaseModel):
    """Qué se puede hacer con la factura según su estado. Con `bloqueos` no vacío, no."""
    accion: Literal["reabrir", "archivar", "desarchivar"]
    bloqueos: list[str] = []
    cantidad: int
    importe_total: Decimal


class FacturaDetalleOut(BaseModel):
    id_factura: int
    periodo: str
    periodo_label: str
    cod_obra: str
    estado: Optional[str] = None
    estado_doctor: Optional[str] = None
    version: int = 1                # 1 = original; 2+ = factura complementaria
    es_complemento: bool = False
    archivado: Optional[ArchivadoOut] = None   # sólo si `estado` es 'I'
    # Datos de la cabecera para el encabezado del listado (ver `_datos_cabecera_factura`).
    nombre_obra_social: Optional[str] = None
    numeros_factura: list[str] = []
    fecha_cierre: Optional[datetime.date] = None
    fecha_envio: Optional[datetime.date] = None
    fecha_recepcion: Optional[datetime.date] = None
    cerrada_por: Optional[str] = None
    creada_por: Optional[str] = None
    creada_en: Optional[datetime.datetime] = None
    documento_url: Optional[str] = None
    afip: Optional[str] = None
    otras_versiones: list[dict] = []   # [{id_factura, version}] del mismo período y OS
    total_prestaciones: int
    # Suma de TODAS las prestaciones (auditadas y no): la «proyección a facturar».
    total_importe: Decimal
    # Documentación digital (sólo con la obra social habilitada). Ahí «Total a facturar» suma
    # únicamente lo auditado (`total_auditado`) y no se cierra con prestaciones sin auditar.
    # Sin ella, `total_auditado` es igual a `total_importe` y no se bloquea nada.
    documentacion_digital: bool = False
    total_auditado: Decimal = Decimal("0")
    total_proyectado: Decimal = Decimal("0")
    sin_auditar: int = 0
    requieren_documentos: int = 0
    con_documentos: int = 0
    prestadores: list[PrestadorFacturaGrupoOut]

    @field_validator("cod_obra", mode="before")
    @classmethod
    def _num_to_str(cls, v):
        return str(v) if v is not None else v


# ── Ficha completa de una prestación (pantalla de consulta, solo lectura) ────
# A diferencia de `PrestacionRead` (pensado para precargar el formulario de edición,
# con solo los campos que ese flujo necesita), acá se expone la fila TAL CUAL está en
# la base — sin recortes — más los códigos resueltos a nombre. Es una pantalla de
# auditoría/soporte: lo que se quiere ver es la columna real.
class PrestacionCrudaOut(BaseModel):
    id_detalle_prestaciones: int
    periodo: str
    periodo_label: Optional[str] = None
    created: Optional[datetime.datetime] = None
    usuario: Optional[str] = None
    origen_carga: Optional[str] = None
    estado: Optional[str] = None
    revisado: bool = False
    version: int = 1
    # identificadores
    cod_med: Optional[str] = None
    cod_med_ejecutor: Optional[str] = None
    cod_clinica: Optional[int] = None
    cod_obr: Optional[str] = None
    cod_nom: Optional[str] = None
    nomenclador_id: Optional[int] = None
    nro_orden: Optional[str] = None
    autorizacion: Optional[str] = None
    grupo_equipo_id: Optional[int] = None
    id_especialidad: Optional[int] = None
    # paciente
    dni_p: Optional[str] = None
    nom_ape_p: Optional[str] = None
    diag: Optional[str] = None
    # prestación
    fecha_practica: Optional[datetime.date] = None
    fecha_prescripcion: Optional[datetime.date] = None
    tipo: Optional[str] = None
    tipo_orden: Optional[str] = None
    categoria: Optional[str] = None
    via: Optional[str] = None
    sesion: Optional[int] = None
    cantidad: Optional[int] = None
    porc: Optional[int] = None
    manual: Optional[str] = None            # 'A' automático | 'M' manual
    tipo_prestador: Optional[str] = None    # derivado: Medico | Ayudante | Gastos
    # montos
    honorarios: Optional[Decimal] = None
    gastos: Optional[Decimal] = None
    ayudante: Optional[Decimal] = None
    importe_total: Optional[Decimal] = None
    coseguro: Decimal = Decimal("0")
    # `Any`, no `dict`: es una columna JSON cruda y el desglose del cálculo se
    # persiste como lista en algunos modos (`tipo: "fijo"` trae una lista de
    # componentes), no siempre como objeto.
    calculo_snapshot: Optional[Any] = None
    # validación contra la O.S. (NULL en toda fila que no vino del módulo validaciones)
    validacion_estado: Optional[str] = None
    validacion_detalle: Optional[str] = None
    validacion_respuesta: Optional[Any] = None
    validacion_anulada: bool = False
    orden_path: Optional[str] = None
    orden_url: Optional[str] = None         # derivado con common.files.url_archivo
    # legacy CMC — casi siempre NULL en filas cargadas por este módulo.
    tpo_funcion: Optional[str] = None
    tpo_serv: Optional[str] = None
    cod_med_indica: Optional[str] = None
    codigo_oms: Optional[str] = None
    nro_vias: Optional[int] = None
    fin_semana: Optional[str] = None
    nocturno: Optional[str] = None
    feriado: Optional[str] = None
    urgencia: Optional[str] = None

    # Varias son columnas ENTERAS en la DB legacy pese al String del modelo.
    @field_validator(
        "cod_med", "cod_med_ejecutor", "cod_obr", "cod_nom", "nro_orden",
        "dni_p", "cod_med_indica", "codigo_oms", mode="before",
    )
    @classmethod
    def _num_to_str(cls, v):
        return str(v) if v is not None else v

    @field_validator("created", "fecha_practica", "fecha_prescripcion", mode="before")
    @classmethod
    def _zero_date_to_none(cls, v):
        if isinstance(v, str) and v.startswith("0000-00-00"):
            return None
        return v

    class Config:
        from_attributes = True


class SocioRefOut(BaseModel):
    """Referencia mínima a `listado_medico`. Sin CUIT/documento a propósito: la
    ficha la gobierna `facturacion:leer`, no `medico:leer`."""
    nro_socio: int
    nombre: Optional[str] = None
    matricula_prov: Optional[int] = None
    categoria: Optional[str] = None
    es_organizacion: bool = False


class ObraSocialRefOut(BaseModel):
    nro_obrasocial: int
    nombre: Optional[str] = None


class NomencladorRefOut(BaseModel):
    id: int
    codigo: str
    descripcion: Optional[str] = None
    categoria: Optional[str] = None
    complejidad: Optional[str] = None
    # (Ya no lleva `obra_social_nro`: el catálogo dejó de tener códigos propios de una
    # OS y la columna no existe más en `nm_nomenclador` — leerla rompía la ficha.)
    # True cuando `detalle_facturacion.nomenclador_id` era NULL y la fila se resolvió
    # por (cod_nom, cod_obr) en vez de venir del vínculo persistido.
    resuelto_por_codigo: bool = False

    class Config:
        from_attributes = True


class AfiliadoRefOut(BaseModel):
    """Fila del padrón. `prestacion.nom_ape_p` es la copia desnormalizada al momento
    de cargar — la ficha muestra las dos para que se vea si divergieron."""
    id: int
    dni: str
    nombre: str

    class Config:
        from_attributes = True


class AuditoriaEventoOut(BaseModel):
    """Evento de `audit_log_general` sobre esta prestación.

    Cobertura real, para no prometer de más en la pantalla: el middleware sólo
    audita MUTACIONES (POST/PUT/PATCH/DELETE), nunca GETs — no hay "quién la
    consultó". Y sólo PATCH/DELETE quedan atribuibles a esta fila por el `path`: el
    POST que la creó audita `/prestaciones` sin el id (carga de N ítems a la vez),
    así que "quién y cuándo la creó" salen de `prestacion.usuario` / `created`, no
    de acá.
    """
    id: int
    timestamp: datetime.datetime
    method: str
    status_code: int
    nro_socio: Optional[int] = None
    nombre: Optional[str] = None            # resuelto contra listado_medico
    role: Optional[str] = None
    ip: Optional[str] = None
    request_body: Optional[str] = None


class HistorialEventoOut(BaseModel):
    """Evento de `audit_log_facturacion` (ver `facturacion/historial.py`)."""
    id: int
    ocurrido_en: datetime.datetime
    tipo: str
    estado_antes: Optional[str] = None
    estado_despues: Optional[str] = None
    actor_tipo: str
    actor_socio: Optional[int] = None
    actor_nombre: Optional[str] = None      # resuelto contra listado_medico
    motivo_codigo: Optional[str] = None
    motivo_texto: Optional[str] = None
    cambios: Optional[dict] = None
    contexto: Optional[dict] = None
    fuente: str = "en_vivo"


class EstadoFichaOut(BaseModel):
    """Lo que dice la franja de estado de la ficha. `clase`:

    * `vigente` / `cerrada` / `liquidada`: estado A / C / L.
    * `archivada`: estado I, se archivó su factura.
    * `eliminada_colegio` / `eliminada_medico`: la sacó una persona (estado X).
    * `rechazada_os`: la obra social no la autorizó al validar (estado X).
    * `eliminada`: está en X y no hay forma de saber quién ni por qué (filas
      anteriores al historial que no vienen de una validación).

    Quién, cuándo y por qué salen del último evento de eliminación o rechazo; sin
    historial quedan vacíos. `respuesta_os` es el texto que devolvió la obra social.
    """
    clase: Literal[
        "vigente", "cerrada", "liquidada",
        "eliminada_colegio", "eliminada_medico", "eliminada", "rechazada_os", "archivada",
    ]
    motivo_codigo: Optional[str] = None
    motivo_texto: Optional[str] = None
    actor_tipo: Optional[str] = None
    actor_socio: Optional[int] = None
    actor_nombre: Optional[str] = None
    ocurrido_en: Optional[datetime.datetime] = None
    respuesta_os: Optional[str] = None


class PrestacionFichaOut(BaseModel):
    prestacion: PrestacionCrudaOut
    estado: EstadoFichaOut
    medico: Optional[SocioRefOut] = None
    clinica: Optional[SocioRefOut] = None
    cargado_por: Optional[SocioRefOut] = None   # `usuario` resuelto a nombre
    obra_social: Optional[ObraSocialRefOut] = None
    nomenclador: Optional[NomencladorRefOut] = None
    paciente: Optional[AfiliadoRefOut] = None
    factura: Optional[FacturaRead] = None
    equipo: list[PrestacionRead] = Field(default_factory=list)
    # Historial de la prestación, el más reciente primero.
    historial: list[HistorialEventoOut] = Field(default_factory=list)
    # Peticiones de la auditoría general sobre esta prestación: lo único que hay de las
    # ediciones y eliminaciones anteriores al historial.
    auditoria: list[AuditoriaEventoOut] = Field(default_factory=list)


# ── Registro de facturación (auditoría administrativa, scope facturacion:registro) ──
class CargaPorUsuarioOut(BaseModel):
    usuario: str
    nombre: Optional[str] = None
    cantidad_prestaciones: int
    importe_total: Decimal


class CierresPorUsuarioOut(BaseModel):
    usuario: str
    nombre: Optional[str] = None
    cantidad_facturas: int
    importe_total: Decimal


class ActividadEventoOut(BaseModel):
    tipo: Literal["cierre", "carga"]
    usuario: str
    nombre: Optional[str] = None
    fecha: datetime.datetime
    cod_obra: str
    periodo: str
    referencia: str
    importe: Decimal
