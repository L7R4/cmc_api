"""Schemas de «Copiar precios de una obra social a otra» (ver `copiar_os.py`)."""
import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, model_validator

Paso = Literal["galenos", "codigos", "valores"]


class CopiarOSIn(BaseModel):
    origen_obra_social_nro: int
    destino_obra_social_nro: int
    valores: bool = False  # precios fijos y «por presupuesto», con el alta de sus códigos
    nomencladores: bool = False  # galenos, todos los códigos y precios calculados por galeno
    # «origen»: cada galeno y precio conserva su vigencia desde. «nueva»: todos desde `vigencia`.
    vigencia_modo: Literal["origen", "nueva"] = "origen"
    vigencia: Optional[datetime.date] = None
    # La destino no trabaja con documentación digital y se la quiere habilitar para copiarla.
    habilitar_documentacion: bool = False

    @model_validator(mode="after")
    def _validar(self):
        if self.origen_obra_social_nro == self.destino_obra_social_nro:
            raise ValueError("La obra social de origen y la de destino no pueden ser la misma")
        if not self.valores and not self.nomencladores:
            raise ValueError("Elegí al menos una cosa para copiar")
        if self.vigencia_modo == "nueva" and self.vigencia is None:
            raise ValueError("Falta la fecha de la vigencia nueva")
        return self


class CopiarOSAplicarIn(CopiarOSIn):
    # Las `clave` de los conflictos (galenos y precios) que se sobrescriben; los que no estén acá se
    # saltean. La configuración de los códigos no se elige: se aplica siempre la del origen.
    sobrescribir: List[str] = Field(default_factory=list)


class CambioOut(BaseModel):
    campo: str
    origen: str
    destino: str


class ConflictoOut(BaseModel):
    clave: str
    codigo: str
    descripcion: Optional[str] = None
    cambios: List[CambioOut] = Field(default_factory=list)
    # Con bloqueo no se puede sobrescribir (p. ej. quedarían fechas invertidas).
    bloqueo: Optional[str] = None
    aviso: Optional[str] = None
    # Si «Sobrescribir todos» lo marca: False cuando el origen está en $0 y el destino no.
    sugerido: bool = True


class OmitidoOut(BaseModel):
    motivo: str
    cantidad: int
    codigos: List[str] = Field(default_factory=list)  # hasta 50, de muestra


class BloqueOut(BaseModel):
    paso: Paso
    nuevos: int = 0
    iguales: int = 0
    actualizan: int = 0  # códigos que toman la configuración del origen
    conflictos: List[ConflictoOut] = Field(default_factory=list)
    omitidos: List[OmitidoOut] = Field(default_factory=list)


class DocumentacionPreviaOut(BaseModel):
    origen_habilitada: bool
    destino_habilitada: bool
    codigos_origen: int  # códigos del origen que la llevan
    # Con la destino deshabilitada: códigos suyos ya marcados, que empezarían a exigirla.
    codigos_destino_marcados: int


class CopiarOSPreviaOut(BaseModel):
    origen_nombre: str
    destino_nombre: str
    bloques: List[BloqueOut]
    avisos: List[str] = Field(default_factory=list)
    documentacion: DocumentacionPreviaOut


class PasoResultadoOut(BaseModel):
    paso: Paso
    estado: Literal["ok", "parcial", "omitido", "error"] = "ok"
    creados: int = 0
    actualizados: int = 0
    salteados: int = 0  # conflictos que no se eligió sobrescribir
    iguales: int = 0
    omitidos: List[OmitidoOut] = Field(default_factory=list)
    error: Optional[str] = None


class CopiarOSResultadoOut(BaseModel):
    pasos: List[PasoResultadoOut]
    avisos: List[str] = Field(default_factory=list)
    documentacion_habilitada: bool = False  # se habilitó en esta copia
