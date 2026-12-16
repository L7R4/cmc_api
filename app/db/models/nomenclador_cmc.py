"""
Modelos del sistema de nomenclador, valores y precios del CMC.

Todas las tablas usan prefijo nm_ para evitar conflicto con la tabla
legacy 'nomenclador' (app/db/models/legacy.py).
"""
import datetime
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import (
    JSON, DECIMAL, Boolean, Computed, Date, DateTime, Enum, ForeignKey,
    Index, Integer, String, Text, UniqueConstraint, BigInteger, TIMESTAMP,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.common.money import quantize_money
from app.db.base import Base


class NomencladorCMC(Base):
    """Catálogo operativo del Colegio: código + clasificación, nada más. La
    vía/técnica (tradicional/laparoscópica) es un atributo de la prestación, no
    del código (ver detalle_facturacion.via y
    app/modules/nomenclador/service_vias.py).

    `codigo` es identidad única — reestructura del nomenclador completa (fases
    1-3): descripción, especialidades habilitadas, "sin restricción" y
    "requiere autorización" pasaron a vivir por obra social, en `Valor` /
    `ValorEspecialidad` (ver service.py::descripcion_efectiva,
    especialidades_habilitadas_de, requiere_autorizacion_efectiva). El
    Nomenclador Nacional es un catálogo aparte (`NomencladorNacional`), vinculado
    opcionalmente vía `nomenclador_nacional_id`.
    """
    __tablename__ = "nm_nomenclador"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    codigo: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)
    # Descripción DEFAULT del código a nivel catálogo — opcional. No es la fuente de
    # verdad (esa sigue siendo `Valor.descripcion`, por obra social — ver
    # `service.descripcion_efectiva`): es el valor que se ofrece para precargar al
    # crear un Valor nuevo para este código, cuando esa OS todavía no tiene la suya.
    descripcion: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # "Sin restricción de especialidad" DEFAULT a nivel catálogo — opcional, mismo
    # criterio que `descripcion`. NULL = el catálogo no opina; la fuente de verdad
    # sigue siendo `Valor.sin_restriccion_especialidad`, por (OS, código). Se ofrece
    # para precargar el campo al crear un Valor nuevo para este código.
    sin_restriccion_especialidad: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    categoria: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    complejidad: Mapped[Optional[str]] = mapped_column(
        Enum("baja", "media", "alta", name="nm_complejidad_enum"), nullable=True
    )
    # Código NN al que corresponde este código del Colegio. Opcional: no todo
    # código del Colegio tiene equivalente nacional. Varios códigos del Colegio
    # pueden apuntar al mismo NN (ver NomencladorNacional).
    nomenclador_nacional_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("nm_nomenclador_nacional.id"), nullable=True
    )
    activo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    observacion: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    habilitaciones_medico: Mapped[List["MedicoCodigoHabilitado"]] = relationship(
        back_populates="nomenclador", cascade="all, delete-orphan"
    )
    valores: Mapped[List["Valor"]] = relationship(back_populates="nomenclador")
    nomenclador_nacional: Mapped[Optional["NomencladorNacional"]] = relationship(
        back_populates="codigos_colegio", lazy="joined"
    )

    __table_args__ = (
        Index("ix_nm_nomenclador_complejidad", "complejidad"),
        Index("ix_nm_nomenclador_nn", "nomenclador_nacional_id"),
    )


class NomencladorNacional(Base):
    """Catálogo del Nomenclador Nacional (fase 1 de la reestructura): código,
    descripción y unidades default propias, independientes del código del Colegio.

    Antes esto vivía mezclado en `NomencladorCMC` (`codigo_nacional` +
    `unidades_*`), lo que impedía tener más de un código del Colegio apuntando al
    mismo NN con datos consistentes. Acá es al revés: uno o varios
    `NomencladorCMC.nomenclador_nacional_id` pueden apuntar a la misma fila.

    Alimenta la generación automática de Valores NN (ver
    `service.py::generar_valores_nn_por_rangos`): las unidades acá son las que se
    usan para calcular Honorarios/Ayudante/Gastos contra los galenos de la OS.
    """
    __tablename__ = "nm_nomenclador_nacional"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    codigo: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)
    descripcion: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    unidades_honorarios: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(10, 2), nullable=True)
    unidades_ayudante: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(10, 2), nullable=True)
    unidades_gastos: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(10, 2), nullable=True)
    categoria: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    complejidad: Mapped[Optional[str]] = mapped_column(
        Enum("baja", "media", "alta", name="nm_complejidad_nacional_enum"), nullable=True
    )
    activo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    codigos_colegio: Mapped[List["NomencladorCMC"]] = relationship(
        back_populates="nomenclador_nacional"
    )

    __table_args__ = (
        Index("ix_nm_nomenclador_nacional_codigo", "codigo"),
        Index("ix_nm_nomenclador_nacional_activo", "activo"),
    )


class MedicoCodigoHabilitado(Base):
    """Excepciones individuales por médico sobre habilitación de códigos."""
    __tablename__ = "nm_medico_codigo_habilitado"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    medico_id: Mapped[int] = mapped_column(
        ForeignKey("listado_medico.ID"), nullable=False
    )
    nomenclador_id: Mapped[int] = mapped_column(
        ForeignKey("nm_nomenclador.id"), nullable=False
    )
    tipo: Mapped[str] = mapped_column(
        Enum("habilita", "inhabilita", name="nm_tipo_habilitacion_enum"), nullable=False
    )
    vigencia_desde: Mapped[Optional[datetime.date]] = mapped_column(Date, nullable=True)
    vigencia_hasta: Mapped[Optional[datetime.date]] = mapped_column(Date, nullable=True)
    motivo: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    observacion: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    activo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    nomenclador: Mapped["NomencladorCMC"] = relationship(back_populates="habilitaciones_medico")

    __table_args__ = (
        Index("ix_nm_mch_medico_nom", "medico_id", "nomenclador_id"),
        Index("ix_nm_mch_tipo", "tipo"),
        Index("ix_nm_mch_vigencia", "vigencia_desde", "vigencia_hasta"),
    )


class Homologador(Base):
    """Mapeo codigo_origen (de la OS) → NomencladorCMC."""
    __tablename__ = "nm_homologador"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # FK lógica a obras_sociales.NRO_OBRASOCIAL (entero, no es PK real en esa tabla)
    obra_social_nro: Mapped[int] = mapped_column(Integer, nullable=False)
    codigo_origen: Mapped[str] = mapped_column(String(50), nullable=False)
    nomenclador_id: Mapped[int] = mapped_column(
        ForeignKey("nm_nomenclador.id"), nullable=False
    )
    descripcion_origen: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    observacion: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    activo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    nomenclador: Mapped["NomencladorCMC"] = relationship()

    __table_args__ = (
        UniqueConstraint(
            "obra_social_nro", "codigo_origen", name="uq_nm_homologador_os_origen"
        ),
        Index("ix_nm_homologador_os_origen", "obra_social_nro", "codigo_origen"),
        Index("ix_nm_homologador_nomenclador", "nomenclador_id"),
    )


class Galeno(Base):
    """
    Precio unitario histórico de galenos/gastos/módulos pactado con cada OS.
    Identidad natural: (obra_social_nro, codigo, nivel, vigencia_desde).
    nivel NULL → el galeno no está nivelado (un único precio unitario).
    nivel N    → una fila por nivel; cada nivel puede tener su propio valor_unitario.
    Además funciona como plantilla por OS: unidades_{honorarios,ayudante,gastos} son
    los defaults por concepto que toma el ValorComponente al asociarse (ver pre-fill).
    """
    __tablename__ = "nm_galenos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    obra_social_nro: Mapped[int] = mapped_column(Integer, nullable=False)
    # Clave-identidad slug derivada del nombre: 'galeno_quirurgico', 'gasto_quirurgico', etc.
    codigo: Mapped[str] = mapped_column(String(100), nullable=False)
    nombre: Mapped[str] = mapped_column(String(200), nullable=False)
    # Nivel del galeno (ej: cirugía adulto niveles 1-7). NULL = sin niveles.
    nivel: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Columna generada para poder declarar la unique con nivel NULL (-1 = sin nivel)
    nivel_key: Mapped[int] = mapped_column(
        Integer, Computed("coalesce(nivel, -1)", persisted=True), nullable=False
    )
    vigencia_desde: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    vigencia_hasta: Mapped[Optional[datetime.date]] = mapped_column(Date, nullable=True)
    valor_unitario: Mapped[Decimal] = mapped_column(DECIMAL(14, 2), nullable=False)
    # Unidades por concepto. En un galeno NIVELADO son el AJUSTE de esta OS sobre la escala
    # del nomenclador (`nm_nomenclador_nivel`): NULL = usa la escala. Defaults que toma el
    # ValorComponente calculable al asociar este galeno a un código con cantidad=0. Si el
    # concepto no tiene unidad acá, el pre-fill cae a nm_nomenclador.unidades_* (NN).
    unidades_honorarios: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(10, 2), nullable=True)
    unidades_ayudante: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(10, 2), nullable=True)
    unidades_gastos: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(10, 2), nullable=True)
    activo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    # Solo para el boletín del médico (/panel/boletin-valores): False lo oculta ahí.
    # Se setea por (OS, código) en todas sus filas; las rotaciones lo heredan.
    visible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    # True → esta OS pactó un PRECIO FIJO POR NIVEL: cada nivel tiene su propio precio
    # (valor_unitario) y se factura como 1 unidad de honorarios (+ el ayudante). False →
    # "calculado": un mismo valor unitario por unidades de la escala del nomenclador.
    precio_por_nivel: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    observacion: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    componentes: Mapped[List["ValorComponente"]] = relationship(back_populates="galeno")

    __table_args__ = (
        UniqueConstraint(
            "obra_social_nro", "codigo", "nivel_key", "vigencia_desde",
            name="uq_nm_galenos_os_codigo_nivel_vig",
        ),
        Index("ix_nm_galenos_os_codigo_nivel", "obra_social_nro", "codigo", "nivel"),
        Index("ix_nm_galenos_vigencia", "vigencia_desde", "vigencia_hasta"),
    )


class GalenoPlantilla(Base):
    """
    Plantillas prearmadas de galenos, cargadas a mano por el programador (sin acceso
    de usuarios ni endpoints de escritura). Un `grupo` agrupa las filas que componen
    un galeno completo listo para instanciar: una fila por nivel (o una sola con
    nivel NULL si no es nivelado).

    El front las consulta (GET) para pre-armar el formulario de
    POST /galenos/crear_niveles: `nombre` + `niveles[]` calzan casi 1:1 con
    GalenoCrearNivelesIn. `valor_unitario` se carga en 0 — es informativo, el precio
    real se pacta por OS al instanciar.

    Sin obra_social_nro (genéricas, reutilizables para cualquier OS) y sin
    vigencia/activo/observacion (no aplican a una plantilla).

    `codigo` es el slug real que tendrá el galeno en nm_galenos al instanciarse
    (debe ser igual a slugify_codigo(nombre), ver GalenoCreate/GalenoCrearNivelesIn).
    `grupo` identifica el conjunto completo, ej. 'cirugia_adulto_de_7_niveles'.
    """
    __tablename__ = "nm_galenos_plantilla"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    grupo: Mapped[str] = mapped_column(String(100), nullable=False)
    codigo: Mapped[str] = mapped_column(String(100), nullable=False)
    nombre: Mapped[str] = mapped_column(String(200), nullable=False)
    nivel: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Columna generada para poder declarar la unique con nivel NULL (-1 = sin nivel)
    nivel_key: Mapped[int] = mapped_column(
        Integer, Computed("coalesce(nivel, -1)", persisted=True), nullable=False
    )
    valor_unitario: Mapped[Decimal] = mapped_column(DECIMAL(14, 2), nullable=False)
    unidades_honorarios: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(10, 2), nullable=True)
    unidades_ayudante: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(10, 2), nullable=True)
    unidades_gastos: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(10, 2), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "grupo", "nivel_key", name="uq_nm_galenos_plantilla_grupo_nivel"
        ),
        Index("ix_nm_galenos_plantilla_grupo", "grupo"),
    )


class NomencladorNivelado(Base):
    """Nomenclador nivelado compartido por las obras sociales (Cirugía adulto 7 y 10
    niveles, Cirugía infantil, FASGO, Urología…): a cada código le corresponde un
    nivel (o N unidades fijas) igual en todas las O.S.; lo que cambia entre ellas es
    el precio del galeno por nivel.

    `galeno_grupo` es el `grupo` de `nm_galenos_plantilla` con el que se cotiza: de
    ahí salen el galeno (slug) y sus niveles. Aplicarlo a una O.S. da de alta los
    códigos y crea sus precios con el galeno del nivel (ver `nivelados.aplicar`).
    """
    __tablename__ = "nm_nomenclador_nivelado"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slug: Mapped[str] = mapped_column(String(60), nullable=False, unique=True)
    nombre: Mapped[str] = mapped_column(String(120), nullable=False)
    galeno_grupo: Mapped[str] = mapped_column(String(100), nullable=False)
    niveles: Mapped[int] = mapped_column(Integer, nullable=False)
    # Recargo (%) de la vía laparoscópica, sólo en los de 10 niveles (los de 7 suben de
    # nivel). Ver `service_vias`.
    recargo_laparoscopia: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(5, 2), nullable=True)
    # 'nivelado' (Cirugía adulto 7/10, infantil, FASGO, Urología…) | 'nacional' (el
    # Nomenclador Nacional: unidades por código en `nm_nomenclador_nacional` y galeno
    # asignado por rango de código — ver service._RANGOS_*). Un único registro 'nacional'.
    tipo: Mapped[str] = mapped_column(String(20), nullable=False, default="nivelado", server_default="nivelado")
    # Galeno (slug de nm_galenos.codigo) de honorarios y ayudante, y el de gastos.
    # Reemplazan a `galeno_grupo` para decidir con qué galeno de la O.S. se cotiza.
    galeno_codigo: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    galeno_gastos_codigo: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True, default="gasto_quirurgico", server_default="gasto_quirurgico"
    )
    # ID_COLEGIO_ESPE de las especialidades a las que se aplica el nomenclador ([7, 30, ...]).
    # NULL o [] = todas las del código. Al aplicarlo a una O.S. sólo se carga precio en las que
    # están en la lista Y habilitadas para el código en esa O.S.
    especialidades: Mapped[Optional[list[int]]] = mapped_column(JSON, nullable=True)
    activo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class NomencladorNivel(Base):
    """ESCALA de un nomenclador nivelado: las unidades de cada nivel. Es la fuente única
    de las unidades (antes vivían en el galeno de cada O.S. y en la plantilla).

    `unidades_ayudante` NULL = el 25 % de las de honorarios (el ayudante se paga a esa
    razón y al facturar se divide según los ayudantes cargados). Una O.S. puede ajustar
    las unidades de un nivel en su galeno (`nm_galenos.unidades_*` no NULL)."""
    __tablename__ = "nm_nomenclador_nivel"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    nomenclador_nivelado_id: Mapped[int] = mapped_column(
        ForeignKey("nm_nomenclador_nivelado.id"), nullable=False
    )
    nivel: Mapped[int] = mapped_column(Integer, nullable=False)
    unidades_honorarios: Mapped[Decimal] = mapped_column(DECIMAL(10, 2), nullable=False)
    unidades_ayudante: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(10, 2), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint("nomenclador_nivelado_id", "nivel", name="uq_nm_nomenclador_nivel"),
    )


class NomencladorNiveladoCodigo(Base):
    """Un código dentro de un nomenclador nivelado: su nivel, o `unidades` fijas
    (FASGO "50 unidades": Honorarios = N × el galeno de nivel 1). Exactamente uno de
    los dos — MySQL 5.7 no aplica CHECK, lo valida el schema."""
    __tablename__ = "nm_nomenclador_nivelado_codigo"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    nomenclador_nivelado_id: Mapped[int] = mapped_column(
        ForeignKey("nm_nomenclador_nivelado.id"), nullable=False
    )
    nomenclador_id: Mapped[int] = mapped_column(ForeignKey("nm_nomenclador.id"), nullable=False)
    nivel: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    unidades: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(10, 2), nullable=True)
    observacion: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "nomenclador_nivelado_id", "nomenclador_id", name="uq_nm_nivelado_codigo"
        ),
        Index("ix_nm_nivelado_codigo_nomenclador", "nomenclador_id"),
    )


class Valor(Base):
    """
    Variante de precio para un código+OS+vigencia.
    La identidad de la variante es (origen, especialidad_id_colegio):
      origen → categoría/procedencia de la regla de precio; fija la PRIORIDAD del
               lookup (NE > NN). La prioridad NO vive en DB: es la posición en
               ORIGEN_PRIORIDAD (service.py). El String permite sumar orígenes sin migrar.
      especialidad_id_colegio → obligatoria en NE (queda habilitada en
               nm_valor_especialidad para el par) SALVO que el par sea
               sin_restriccion_especialidad: ahí una NE sin especialidad es el precio
               para cualquier médico (service.lookup_precio). NN siempre va NULL.
    El lookup elige por mayor prioridad de origen y, dentro del origen, match de
    especialidad (orden de slots del médico) > sin especialidad.
    Máximo un activo por (obra_social_nro, nomenclador_id, origen, especialidad_id_colegio) — app-level.
    """
    __tablename__ = "nm_valores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    obra_social_nro: Mapped[int] = mapped_column(Integer, nullable=False)
    nomenclador_id: Mapped[int] = mapped_column(
        ForeignKey("nm_nomenclador.id"), nullable=False
    )
    # Categoría/procedencia del valor: 'NE' | 'NN' (validado en código contra
    # schemas.Origen / service.ORIGEN_PRIORIDAD). NO es ENUM de DB para poder sumar
    # orígenes sin migración. La prioridad de lookup se deriva en código.
    origen: Mapped[str] = mapped_column(String(10), nullable=False)
    # Snapshot denormalizado del codigo para consultas rápidas
    codigo: Mapped[str] = mapped_column(String(20), nullable=False)
    # Cómo nombra esta OS al código. NULL solo puede pasar en filas viejas (ver
    # service.descripcion_efectiva: cae al fallback legacy) — el alta manual la
    # exige desde la fase 2 de la reestructura del nomenclador.
    descripcion: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # Nivel numérico que asigna esta OS al código (independiente de complejidad del nomenclador)
    nivel: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Override de complejidad por OS; NULL → hereda NomencladorCMC.complejidad
    complejidad: Mapped[Optional[str]] = mapped_column(
        Enum("baja", "media", "alta", name="nm_valor_complejidad_enum"), nullable=True
    )
    # Override de categoría por OS; NULL → hereda NomencladorCMC.categoria.
    # Decide el `tipo` de la prestación (ver facturacion/service.py::derivar_tipo).
    categoria: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # ¿La práctica necesita autorización previa de esta obra social? `None` = nadie
    # cargó nada, se interpreta como False (ver service.requiere_autorizacion_efectiva).
    requiere_autorizacion: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    # True → exime de la validación de especialidad habilitada (ver
    # nm_valor_especialidad / service.especialidades_habilitadas_de) para este
    # código EN esta OS.
    sin_restriccion_especialidad: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    # FK lógica a especialidad.ID_COLEGIO_ESPE — variante de precio por especialidad
    especialidad_id_colegio: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    # Máximo de ayudantes admitidos para este código+OS. NULL = no lleva ayudantes (0).
    cantidad_ayudantes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Lo que el afiliado paga de su bolsillo por esta práctica en esta OS — mismo
    # concepto y misma semántica que `detalle_facturacion.coseguro` (se descuenta
    # del total a liquidar). Es metadato de la variante, no de la ecuación de
    # precio: cambiarlo no exige abrir una vigencia nueva.
    coseguro: Mapped[Decimal] = mapped_column(
        DECIMAL(14, 2), nullable=False, default=0, server_default="0"
    )
    # True → el código se factura "por presupuesto": no hay precio pactado en el
    # sistema, la OS informa el importe por fuera. Los componentes H/G/A quedan en 0
    # y el operador carga el monto a mano al facturar (modo manual).
    por_presupuesto: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    # Nomenclador (`nm_nomenclador_nivelado`) con el que se factura este valor: sus
    # componentes salen de la escala de ese nomenclador y del galeno de la O.S. NULL = valor
    # fijo o armado a mano (galeno × cantidad libres).
    nomenclador_nivelado_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    vigencia_desde: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    vigencia_hasta: Mapped[Optional[datetime.date]] = mapped_column(Date, nullable=True)
    estado: Mapped[str] = mapped_column(
        Enum("activo", "cerrado", name="nm_estado_valor_enum"),
        nullable=False,
        default="activo",
        server_default="activo",
    )
    observacion: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    nomenclador: Mapped["NomencladorCMC"] = relationship(back_populates="valores")
    componentes: Mapped[List["ValorComponente"]] = relationship(
        back_populates="valor", cascade="all, delete-orphan", lazy="selectin"
    )
    # Sin relationship ORM a ValorEspecialidad a propósito: la clave (obra_social_nro,
    # codigo) no es única en ninguna de las dos tablas (varios Valor por rotación de
    # vigencia/variante NE comparten par, y hay una fila de ValorEspecialidad por
    # especialidad). Se consulta directo por (obra_social_nro, codigo) desde
    # service.py — ver especialidades_habilitadas_de.

    @property
    def modalidad(self) -> str:
        """Modalidad de la ecuación: 'por_presupuesto' | 'galeno' | 'fijo'.

        Homogénea por validación: todos los componentes son calculables o todos fijos.
        """
        if self.por_presupuesto:
            return "por_presupuesto"
        if any(c.galeno_id is not None for c in self.componentes):
            return "galeno"
        return "fijo"

    __table_args__ = (
        Index("ix_nm_valores_os_nom", "obra_social_nro", "nomenclador_id"),
        Index("ix_nm_valores_especialidad", "especialidad_id_colegio"),
        Index("ix_nm_valores_origen", "origen"),
        Index("ix_nm_valores_codigo", "codigo"),
        Index("ix_nm_valores_vigencia", "vigencia_desde", "vigencia_hasta"),
        # Índice cubriente de GET /api/valores_nm/actualizaciones: agrupa por
        # (vigencia_desde, obra_social_nro) sin tocar la tabla. Ya existía en
        # la base (migración vigos1dx0001) pero faltaba declararlo acá — un
        # autogenerate lo habría visto como índice de más y propuesto borrarlo.
        # Ver auditoría A-02.
        Index("ix_nm_valores_vigencia_os", "vigencia_desde", "obra_social_nro"),
        Index("ix_nm_valores_nivel", "nivel"),
        Index("ix_nm_valores_complejidad", "complejidad"),
        Index("ix_nm_valores_estado", "estado"),
        Index("ix_nm_valores_por_presupuesto", "por_presupuesto"),
        Index("ix_nm_valores_nomenclador_nivelado", "nomenclador_nivelado_id"),
    )


class ValorComponente(Base):
    """Fórmula de cálculo de un Valor: componentes fijos y calculables por galeno."""
    __tablename__ = "nm_valor_componentes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    valor_id: Mapped[int] = mapped_column(ForeignKey("nm_valores.id"), nullable=False)
    concepto: Mapped[str] = mapped_column(
        Enum("Honorarios", "Ayudante", "Gastos", name="nm_concepto_componente_enum"),
        nullable=False,
    )
    # Non-null si cantidad > 0 (calculable). Null si precio fijo (cantidad = 0).
    galeno_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("nm_galenos.id"), nullable=True
    )
    # 0 = precio fijo; > 0 = unidades del galeno a multiplicar.
    #
    # DECIMAL(16,4) — 12 dígitos enteros, el mismo rango que `valor_unitario` y
    # `precio_total`. Era DECIMAL(10,4) hasta el 2026-08-27 y ese techo de 999.999
    # no alcanzaba: hay obras sociales que modelan el galeno con valor_unitario 1 y
    # ponen el importe entero acá, así que `cantidad` tiene que poder representar
    # lo mismo que una columna de dinero. Pasarse no fallaba en producción (el
    # sql_mode de prod no tiene STRICT_TRANS_TABLES): MySQL clavaba el valor en el
    # máximo y seguía. 643 componentes de la OS 81 quedaron así.
    cantidad: Mapped[Decimal] = mapped_column(
        DECIMAL(16, 4), nullable=False, default=Decimal("0"), server_default="0"
    )
    # Solo se usa cuando galeno_id IS NULL (precio fijo embebido)
    valor_unitario: Mapped[Optional[Decimal]] = mapped_column(DECIMAL(14, 2), nullable=True)
    orden: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    activo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    observacion: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    valor: Mapped["Valor"] = relationship(back_populates="componentes")
    galeno: Mapped[Optional["Galeno"]] = relationship(back_populates="componentes", lazy="joined")

    # Campos derivados para la API (galeno viene lazy="joined": sin queries extra).
    @property
    def tipo(self) -> str:
        """'calculable' (precio del galeno × cantidad) | 'fijo' (precio embebido)."""
        return "calculable" if self.galeno_id is not None else "fijo"

    @property
    def galeno_codigo(self) -> Optional[str]:
        return self.galeno.codigo if self.galeno else None

    @property
    def galeno_nivel(self) -> Optional[int]:
        return self.galeno.nivel if self.galeno else None

    @property
    def precio_unitario(self) -> Optional[Decimal]:
        """VU efectivo a mostrar: del galeno si es calculable, del componente si es fijo."""
        if self.galeno_id is not None:
            return self.galeno.valor_unitario if self.galeno else None
        return self.valor_unitario

    @property
    def subtotal(self) -> Decimal:
        """Aporte del componente al precio: cantidad × VU (calculable) o VU fijo.
        Redondeado a 2 decimales — cantidad es DECIMAL(10,4), sin quantize el producto
        arrastra hasta 6 decimales."""
        if self.galeno_id is not None:
            vu = self.galeno.valor_unitario if self.galeno else Decimal("0")
            return quantize_money(self.cantidad * vu)
        return self.valor_unitario or Decimal("0")

    __table_args__ = (
        Index("ix_nm_vc_valor_id", "valor_id"),
        Index("ix_nm_vc_galeno_id", "galeno_id"),
    )


class HistorialPrecioCodigo(Base):
    """
    Tabla operativa materializada. Se consulta con lookup O(1) al cargar prestaciones.
    Se escribe SOLO por el motor de service.py; nunca manualmente.
    precio_total = suma de los 3 componentes del Valor (no hay opcionales).
    """
    __tablename__ = "nm_historial_precio_codigo"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    nomenclador_id: Mapped[int] = mapped_column(
        ForeignKey("nm_nomenclador.id"), nullable=False
    )
    obra_social_nro: Mapped[int] = mapped_column(Integer, nullable=False)
    # Categoría/procedencia del valor (NE|NN) — parte de la identidad de la variante
    origen: Mapped[str] = mapped_column(String(10), nullable=False)
    # Variante del valor al que pertenece esta fila (NULL = sin especialidad)
    especialidad_id_colegio: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Columna generada para la unique con NULL (-1 = variante base)
    especialidad_key: Mapped[int] = mapped_column(
        Integer, Computed("coalesce(especialidad_id_colegio, -1)", persisted=True),
        nullable=False,
    )
    vigencia_desde: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    vigencia_hasta: Mapped[Optional[datetime.date]] = mapped_column(Date, nullable=True)
    precio_total: Mapped[Decimal] = mapped_column(DECIMAL(14, 2), nullable=False)
    valores_id: Mapped[int] = mapped_column(ForeignKey("nm_valores.id"), nullable=False)
    # JSON con desglose: [{concepto, tipo, galeno_codigo, cantidad, valor_unitario, subtotal}]
    componentes_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    motivo_cambio: Mapped[str] = mapped_column(
        Enum(
            "carga_inicial",
            "galeno_actualizado",
            "valor_fijo_actualizado",
            "valores_estructura",
            "replicacion",
            "reversion",
            "migracion_legacy",
            name="nm_motivo_cambio_enum",
        ),
        nullable=False,
    )
    # ID del galeno / valores que disparó este cambio
    referencia_cambio_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Cuándo se registró el cambio en el sistema (≠ vigencia_desde)
    fecha_cambio: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    nomenclador: Mapped["NomencladorCMC"] = relationship()
    valores: Mapped["Valor"] = relationship()

    __table_args__ = (
        UniqueConstraint(
            "nomenclador_id", "obra_social_nro", "origen", "especialidad_key", "vigencia_desde",
            name="uq_nm_historial_precio",
        ),
        Index(
            "ix_nm_historial_nom_os_vigencia",
            "nomenclador_id", "obra_social_nro", "vigencia_desde", "vigencia_hasta",
        ),
        Index("ix_nm_historial_os_vigencia", "obra_social_nro", "vigencia_desde"),
        Index("ix_nm_historial_motivo", "motivo_cambio"),
        Index("ix_nm_historial_fecha_cambio", "fecha_cambio"),
    )


class ValorDocumento(Base):
    """Documento respaldatorio de una vigencia de valores de una obra social.

    Cada actualización de valores tiene **dos registros** que hay que poder
    mirar juntos: los precios cargados en `nm_valores` (la grilla) y el papel
    con el que llegaron —la nota de la obra social, el Excel que mandó, el CSV
    que se importó—. Hasta ahora sólo quedaba lo primero, y cuando alguien
    preguntaba de dónde salía un valor de hace ocho meses no había nada que
    mostrar.

    La clave es `(obra_social_nro, vigencia_desde)` y **no** un FK a
    `nm_valores.id`: el documento respalda la actualización entera —cientos de
    filas de `nm_valores` que comparten `vigencia_desde`—, no un código suelto.
    Atarlo a una fila obligaría a elegir una arbitrariamente y a perder el
    adjunto si esa fila se borra.

    Se admite más de un documento por vigencia a propósito: es habitual que la
    OS mande la nota en PDF y la lista de precios en Excel por separado.
    """
    __tablename__ = "nm_valores_documentos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    obra_social_nro: Mapped[int] = mapped_column(Integer, nullable=False)
    # La misma fecha que agrupa las filas de nm_valores de esa actualización.
    vigencia_desde: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    # Nombre con el que el usuario subió el archivo; es lo que se muestra.
    nombre_original: Mapped[str] = mapped_column(String(255), nullable=False)
    # Ruta relativa dentro de `uploads/`. Se sirve por /api/archivos/…
    path: Mapped[str] = mapped_column(String(300), nullable=False)
    content_type: Mapped[str] = mapped_column(String(120), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    # Nota opcional del operador: "addenda al convenio", "lista corregida", etc.
    descripcion: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # ListadoMedico.ID del usuario que lo subió, si se pudo resolver.
    subido_por: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    __table_args__ = (
        # El único acceso real: "los documentos de esta OS", ordenados por
        # vigencia. La pantalla del historial no consulta por ninguna otra cosa.
        Index("ix_nm_valores_doc_os_vigencia", "obra_social_nro", "vigencia_desde"),
    )


class ValorEspecialidad(Base):
    """Especialidades habilitadas para facturar un código EN una obra social —
    fase 1 de la reestructura del nomenclador: reemplaza a `NomencladorEspecialidad`,
    que colgaba del código del Colegio y necesitaba resolver precedencia
    Colegio/OS en cada consulta (ver `service.especialidades_habilitadas_de`).

    La clave es directamente `(obra_social_nro, codigo)`: una sola fila por
    especialidad habilitada en esa combinación, sin duplicarse por variante NE
    ni por rotación de vigencia de `nm_valores` (a diferencia de si colgara de
    `valor_id`). Se edita desde el modal de Valores
    (`nomenclador/routes_valores.py`).

    `codigo` es un string sin FK real, igual que `Valor.codigo` — la API valida
    que el código exista en `nm_nomenclador` antes de insertar acá.
    """
    __tablename__ = "nm_valor_especialidad"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    obra_social_nro: Mapped[int] = mapped_column(Integer, nullable=False)
    codigo: Mapped[str] = mapped_column(String(20), nullable=False)
    # FK lógica a especialidad.ID_COLEGIO_ESPE (no es PK real en esa tabla, igual
    # que en NomencladorEspecialidad/Valor.especialidad_id_colegio)
    especialidad_id_colegio: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "obra_social_nro", "codigo", "especialidad_id_colegio",
            name="uq_nm_valor_especialidad",
        ),
        Index("ix_nm_valor_especialidad_os_codigo", "obra_social_nro", "codigo"),
        Index("ix_nm_valor_especialidad_especialidad", "especialidad_id_colegio"),
    )


class NomencladorPlantillaEspecialidad(Base):
    """Especialidades SUGERIDAS para un código a nivel catálogo (sin obra social).

    Es sólo una plantilla: no habilita a nadie a facturar. La habilitación real
    sigue viviendo en `nm_valor_especialidad`, por (obra_social_nro, codigo), y
    se escribe recién cuando la plantilla se aplica a una obra social (ver
    `aplicar_plantilla.py`). Reemplaza en espíritu a la vieja
    `nm_nomenclador_especialidad` y se cargó inicialmente desde `espe_cod`.

    `codigo` es un string sin FK, igual que `ValorEspecialidad.codigo`.
    """
    __tablename__ = "nm_plantilla_especialidad_codigo"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    codigo: Mapped[str] = mapped_column(String(20), nullable=False)
    # FK lógica a especialidad.ID_COLEGIO_ESPE
    especialidad_id_colegio: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "codigo", "especialidad_id_colegio", name="uq_nm_plantilla_esp_codigo"
        ),
        Index("ix_nm_plantilla_esp_codigo", "codigo"),
    )


class CodigoObraSocial(Base):
    """El código DADO DE ALTA en una obra social (etapa 3 del flujo del nomenclador:
    código → quién factura → alta en O.S. → precio).

    Que exista la fila dice que la obra social reconoce el código, aunque todavía no
    tenga precio: facturación lo admite (y, sin precio, lo carga en $0 si
    `CARGA_SIN_PRECIO` lo permite, marcado `sin_valorizar`). Sin fila, el código no
    está en esa O.S.

    Guarda los datos del PAR (obra social, código) que antes sólo vivían repetidos en
    cada `Valor` activo: descripción en la O.S., "sin restricción", autorización,
    ayudantes, categoría y complejidad. Mientras dure la migración se mantienen
    sincronizados en las dos tablas (`alta_os.sincronizar_valores`): las variantes
    de precio siguen leyéndolos de `Valor`, y lo que no tiene precio los lee de acá.
    El coseguro NO está acá: es del precio (vive en `Valor`).

    Quién factura (las especialidades) sigue en `nm_valor_especialidad`.
    """
    __tablename__ = "nm_codigo_obra_social"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    obra_social_nro: Mapped[int] = mapped_column(Integer, nullable=False)
    nomenclador_id: Mapped[int] = mapped_column(ForeignKey("nm_nomenclador.id"), nullable=False)
    # Snapshot del código, igual que `Valor.codigo` (clave de nm_valor_especialidad).
    codigo: Mapped[str] = mapped_column(String(20), nullable=False)
    descripcion: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    categoria: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    complejidad: Mapped[Optional[str]] = mapped_column(
        Enum("baja", "media", "alta", name="nm_cos_complejidad_enum"), nullable=True
    )
    requiere_autorizacion: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    cantidad_ayudantes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sin_restriccion_especialidad: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    # La prestación de este código exige documentación digital. Sólo cuenta si la obra
    # social la tiene habilitada (`ObrasSociales.documentacion_digital`).
    requiere_documentacion: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    # A quién se le pide, si la exige: 'todos', 'solo' a los de `DocumentacionCodigoMedico`, o a
    # todos 'excepto' esos (ver `facturacion/documentacion.py`).
    documentacion_alcance: Mapped[str] = mapped_column(
        Enum("todos", "solo", "excepto", name="nm_cos_doc_alcance_enum"),
        nullable=False, default="todos", server_default="todos",
    )
    observacion: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    estado: Mapped[str] = mapped_column(
        Enum("activo", "suspendido", name="nm_cos_estado_enum"),
        nullable=False, default="activo", server_default="activo",
    )
    creado_por: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint("obra_social_nro", "nomenclador_id", name="uq_nm_codigo_os"),
        Index("ix_nm_codigo_os_os_codigo", "obra_social_nro", "codigo"),
        Index("ix_nm_codigo_os_nomenclador", "nomenclador_id"),
    )


class DocumentacionCodigoMedico(Base):
    """La lista de médicos de un código en una obra social con `documentacion_alcance` 'solo' o
    'excepto'. Con 'solo', `desde` dice a partir de qué fecha de carga se le pide."""
    __tablename__ = "documentacion_codigo_medico"
    __table_args__ = (Index("ix_documentacion_codigo_medico_socio", "nro_socio"),)

    codigo_os_id: Mapped[int] = mapped_column(
        ForeignKey("nm_codigo_obra_social.id", ondelete="CASCADE"), primary_key=True, autoincrement=False,
    )
    # NRO_SOCIO, como `DetalleFacturacionCMC.cod_med`.
    nro_socio: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    desde: Mapped[datetime.datetime] = mapped_column(TIMESTAMP, nullable=False, server_default=func.now())
    agregado_por: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)


class NomencladorDescripcionLegacy(Base):
    """Copia de solo lectura de las descripciones que tenía `nm_nomenclador` antes
    de la fase 1 de la reestructura del nomenclador (ver plan de migración).

    Fallback de `descripcion_efectiva` para los pares (código, OS) que ya tienen
    prestaciones facturadas pero ningún `Valor` activo en esa OS donde guardar su
    propia descripción — sin este respaldo esos reportes/PDFs mostrarían el
    nombre del código vacío. Tabla temporaria: se elimina recién cuando esos
    pares tengan descripción por otro medio (ver obstáculo 2 del plan).

    `nomenclador_id` es el id que tenía la fila en `nm_nomenclador` al momento
    del backfill — no es FK (esa fila puede fusionarse o eliminarse más
    adelante en la reestructura sin arrastrar a esta tabla).
    """
    __tablename__ = "nm_nomenclador_descripcion_legacy"

    nomenclador_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    obra_social_nro: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    codigo: Mapped[str] = mapped_column(String(20), nullable=False)
    descripcion: Mapped[str] = mapped_column(String(255), nullable=False)

    __table_args__ = (
        Index("ix_nm_nom_desc_legacy_codigo", "codigo"),
    )
